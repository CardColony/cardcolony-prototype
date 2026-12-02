"""Expose the local CardColony web service on one LAN address."""

import argparse
import ipaddress
from contextlib import asynccontextmanager

import httpx
import uvicorn
from starlette.applications import Starlette
from starlette.middleware.trustedhost import TrustedHostMiddleware
from starlette.requests import Request
from starlette.responses import PlainTextResponse, StreamingResponse
from starlette.routing import Route

UPSTREAM = httpx.URL("http://127.0.0.1:5700")
HOP_HEADERS = {
    b"connection", b"keep-alive", b"proxy-authenticate", b"proxy-authorization",
    b"te", b"trailer", b"transfer-encoding", b"upgrade",
}


def end_to_end_headers(headers, omit=()):
    hop = HOP_HEADERS.union(omit)
    for name, value in headers:
        if name.lower() == b"connection":
            hop.update(part.strip().lower() for part in value.split(b","))
    return [(name, value) for name, value in headers if name.lower() not in hop]


def create_app(host, port, subnet):
    origin = f"http://{host}:{port}"

    @asynccontextmanager
    async def http_client(app):
        async with httpx.AsyncClient(
            timeout=httpx.Timeout(5.0, read=None, write=30.0),
            trust_env=False,
        ) as client:
            app.state.http_client = client
            yield

    async def proxy(request: Request):
        if request.client is None or ipaddress.ip_address(request.client.host) not in subnet:
            return PlainTextResponse("此入口仅供当前局域网使用。", status_code=403)
        if request.method not in ("GET", "HEAD", "OPTIONS"):
            if request.headers.get("origin", origin) != origin:
                return PlainTextResponse("访问来源不匹配。", status_code=403)

        path = request.scope["raw_path"]
        query = request.scope["query_string"]
        url = UPSTREAM.copy_with(raw_path=path + (b"?" + query if query else b""))
        headers = end_to_end_headers(
            request.headers.raw,
            (b"authorization", b"forwarded", b"x-forwarded-for", b"x-forwarded-host",
             b"x-forwarded-port", b"x-forwarded-proto"),
        )
        headers.append((b"x-forwarded-for", request.client.host.encode("ascii")))
        body = request.stream() if (
            "content-length" in request.headers or "transfer-encoding" in request.headers
        ) else None
        client = request.app.state.http_client
        upstream_request = client.build_request(request.method, url, headers=headers, content=body)
        try:
            upstream = await client.send(upstream_request, stream=True)
        except httpx.TransportError:
            return PlainTextResponse("CardColony 主服务暂不可用。", status_code=502)

        async def relay():
            try:
                async for chunk in upstream.aiter_raw():
                    yield chunk
            finally:
                await upstream.aclose()

        response = StreamingResponse(relay(), status_code=upstream.status_code)
        response.raw_headers = end_to_end_headers(upstream.headers.raw)
        return response

    app = Starlette(
        routes=[Route("/{path:path}", proxy,
                      methods=["GET", "HEAD", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"])],
        lifespan=http_client,
    )
    app.add_middleware(TrustedHostMiddleware, allowed_hosts=[host])
    return app


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--host", required=True, type=ipaddress.IPv4Address)
    parser.add_argument("--subnet", required=True, type=ipaddress.IPv4Network)
    parser.add_argument("--port", type=int, default=5780)
    args = parser.parse_args()
    if not args.host.is_private or args.host.is_loopback or args.host.is_unspecified:
        parser.error("--host must be the computer's private LAN address")
    if args.host not in args.subnet or not args.subnet.is_private:
        parser.error("--subnet must be the private network containing --host")
    host = str(args.host)
    uvicorn.run(create_app(host, args.port, args.subnet),
                host=host, port=args.port, access_log=False, proxy_headers=False)


if __name__ == "__main__":
    main()
