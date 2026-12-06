"use strict";

const fs = require("node:fs");
const http = require("node:http");
const path = require("node:path");

const ROOT = path.resolve(__dirname);
const MIME_TYPES = {
	".css": "text/css; charset=utf-8",
	".html": "text/html; charset=utf-8",
	".js": "text/javascript; charset=utf-8",
	".png": "image/png",
	".svg": "image/svg+xml",
};

function localBackendUrl(value = process.env.REALITYLENS_BACKEND_URL || "http://127.0.0.1:8000") {
	const target = new URL(value);
	if (target.protocol !== "http:" || !["127.0.0.1", "localhost", "[::1]"].includes(target.hostname)
		|| target.username || target.password || target.pathname !== "/" || target.search || target.hash) {
		throw new Error("Development API proxy only accepts a local HTTP backend origin.");
	}
	return target;
}

function createDevServer({ backendUrl = localBackendUrl(), root = ROOT } = {}) {
	const backend = typeof backendUrl === "string" ? localBackendUrl(backendUrl) : backendUrl;
	const staticRoot = path.resolve(root);
	return http.createServer((request, response) => {
		let parsed;
		try {
			parsed = new URL(request.url, "http://127.0.0.1");
		} catch {
			response.writeHead(400).end("Bad request");
			return;
		}

		if (parsed.pathname === "/api" || parsed.pathname.startsWith("/api/")) {
			const proxy = http.request({
				protocol: backend.protocol,
				hostname: backend.hostname,
				port: backend.port || 80,
				path: `${parsed.pathname}${parsed.search}`,
				method: request.method,
				headers: { ...request.headers, host: backend.host },
			}, (upstream) => {
				response.writeHead(upstream.statusCode || 502, upstream.headers);
				upstream.pipe(response);
			});
			proxy.on("error", () => {
				if (!response.headersSent) response.writeHead(502, { "content-type": "text/plain; charset=utf-8" });
				response.end("Local API backend is unavailable.");
			});
			request.pipe(proxy);
			return;
		}

		if (request.method !== "GET" && request.method !== "HEAD") {
			response.writeHead(405, { allow: "GET, HEAD" }).end("Method not allowed");
			return;
		}

		let relativePath;
		try {
			relativePath = decodeURIComponent(parsed.pathname).replace(/^\/+/, "") || "index.html";
		} catch {
			response.writeHead(400).end("Bad request");
			return;
		}
		const filePath = path.resolve(staticRoot, relativePath);
		if (filePath !== staticRoot && !filePath.startsWith(`${staticRoot}${path.sep}`)) {
			response.writeHead(403).end("Forbidden");
			return;
		}
		fs.stat(filePath, (error, stat) => {
			const resolvedPath = !error && stat.isDirectory() ? path.join(filePath, "index.html") : filePath;
			fs.readFile(resolvedPath, (readError, content) => {
				if (readError) {
					response.writeHead(404).end("Not found");
					return;
				}
				response.writeHead(200, {
					"content-type": MIME_TYPES[path.extname(resolvedPath).toLowerCase()] || "application/octet-stream",
					"cache-control": "no-store",
				});
				if (request.method === "HEAD") response.end();
				else response.end(content);
			});
		});
	});
}

if (require.main === module) {
	const port = Number(process.env.REALITYLENS_FRONTEND_PORT || 5173);
	if (!Number.isInteger(port) || port < 1 || port > 65535) throw new Error("Frontend port is invalid.");
	const server = createDevServer();
	server.listen(port, "127.0.0.1", () => {
		console.log(`RealityLens frontend available at http://127.0.0.1:${port}`);
	});
}

module.exports = { createDevServer, localBackendUrl };
