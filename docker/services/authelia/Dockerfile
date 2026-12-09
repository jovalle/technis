ARG AUTHELIA_BASE=ghcr.io/authelia/authelia:4.39.28

FROM node:26-alpine AS frontend

ARG AUTHELIA_TAG
ARG AUTHELIA_COMMIT

RUN apk add --no-cache git && npm install -g pnpm@12.6.0
RUN git clone --depth 1 --branch "$AUTHELIA_TAG" https://github.com/authelia/authelia.git /src \
    && test "$(git -C /src rev-parse HEAD)" = "$AUTHELIA_COMMIT"
WORKDIR /src
COPY docker/services/authelia/frontend.patch /tmp/frontend.patch
RUN git apply /tmp/frontend.patch
COPY assets/logo.svg web/public/static/media/technis-logo.svg
COPY docker/services/authelia/frontend/inter-latin.woff2 web/public/static/media/inter-latin.woff2
RUN cd web \
    && pnpm install --frozen-lockfile --ignore-scripts \
    && pnpm exec vitest run src/views/LoginPortal/FirstFactor/FirstFactorForm.test.tsx \
    && pnpm build \
    && rm -rf node_modules

FROM golang:1.27.1-bookworm AS backend

ARG AUTHELIA_TAG
ARG AUTHELIA_COMMIT
WORKDIR /src
COPY --from=frontend /src .
RUN cp -r api internal/server/public_html/api \
    && GOTOOLCHAIN=auto CGO_ENABLED=1 go build -trimpath \
       -ldflags="-s -w -X github.com/authelia/authelia/v4/internal/utils.BuildTag=$AUTHELIA_TAG -X github.com/authelia/authelia/v4/internal/utils.BuildState=tagged -X github.com/authelia/authelia/v4/internal/utils.BuildCommit=$AUTHELIA_COMMIT -X github.com/authelia/authelia/v4/internal/utils.BuildExtra=technis" \
       -o /authelia ./cmd/authelia

FROM ${AUTHELIA_BASE}
COPY --from=backend /authelia /app/authelia
COPY assets/logo.png assets/favicon.ico /app/assets/
COPY docker/services/authelia/frontend/OFL.txt /app/INTER-OFL.txt
