# imessage-server: the BlueBubbles-compatible API (see ../README section in the
# repo README, "iMessage server"). Node 22 on Debian so better-sqlite3 uses its
# prebuilt binary.
FROM node:22-bookworm-slim
WORKDIR /app
COPY package.json package-lock.json ./
RUN npm ci --omit=dev && npm cache clean --force
COPY src/ src/
ENV NODE_ENV=production
USER node
EXPOSE 1234 1235
HEALTHCHECK --interval=30s --timeout=5s --start-period=20s \
  CMD node -e "fetch('http://127.0.0.1:1235/healthz').then(r=>process.exit(r.ok?0:1)).catch(()=>process.exit(1))"
CMD ["node", "src/main.js"]
