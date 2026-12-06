# syntax=docker/dockerfile:1
# check=error=true

FROM golang:1.27.4-alpine AS build

WORKDIR /app

RUN --mount=from=gomodcache,target=/gomodcache \
    --mount=type=cache,id=fromgomodcache,target=/go/pkg/mod/,sharing=locked \
    --mount=type=bind,source=go.sum,target=go.sum \
    --mount=type=bind,source=go.mod,target=go.mod \
    cp -R /gomodcache/. /go/pkg/mod/ && \
    go mod download -x

RUN --mount=from=gomodcache,target=/gomodcache \
    --mount=from=gocache,target=/gocache \
    --mount=type=cache,id=fromgomodcache,target=/go/pkg/mod/,sharing=locked \
    --mount=type=cache,id=fromgocache,target=/root/.cache/go-build,sharing=locked \
    --mount=type=bind,target=. \
    cp -R /gomodcache/. /go/pkg/mod/ && \
    cp -R /gocache/. /root/.cache/go-build/ && \
    CGO_ENABLED=0 go build -ldflags="-s" -trimpath -o /bin/server .

FROM cgr.dev/chainguard/static:latest@sha256:399c8cb4858f05aaa33f43f02a2e75f28d40f016c0f86e5ba6075769e3303791

COPY --from=build /bin/server /bin/

ENTRYPOINT ["/bin/server"]
