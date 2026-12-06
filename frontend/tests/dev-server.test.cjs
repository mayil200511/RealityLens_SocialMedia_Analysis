const test = require('node:test');
const assert = require('node:assert/strict');
const http = require('node:http');
const path = require('node:path');
const { createDevServer, localBackendUrl } = require('../dev-server.cjs');

function listen(server) {
	return new Promise((resolve, reject) => {
		server.once('error', reject);
		server.listen(0, '127.0.0.1', () => resolve(server.address().port));
	});
}

function get(port, route) {
	return new Promise((resolve, reject) => {
		http.get(`http://127.0.0.1:${port}${route}`, response => {
			const chunks = [];
			response.on('data', chunk => chunks.push(chunk));
			response.on('end', () => resolve({
				status: response.statusCode,
				body: Buffer.concat(chunks).toString(),
			}));
		}).on('error', reject);
	});
}

function close(server) {
	return new Promise(resolve => server.close(resolve));
}

test('local frontend server serves assets and proxies same-origin API routes', async t => {
	const backend = http.createServer((request, response) => {
		response.writeHead(200, { 'content-type': 'application/json' });
		response.end(JSON.stringify({ path: request.url, status: 'ok' }));
	});
	const backendPort = await listen(backend);
	const frontend = createDevServer({
		backendUrl: `http://127.0.0.1:${backendPort}`,
		root: path.resolve(__dirname, '..'),
	});
	const frontendPort = await listen(frontend);
	t.after(async () => {
		await close(frontend);
		await close(backend);
	});

	const api = await get(frontendPort, '/api/v1/health');
	assert.equal(api.status, 200);
	assert.deepEqual(JSON.parse(api.body), { path: '/api/v1/health', status: 'ok' });

	const landing = await get(frontendPort, '/');
	assert.equal(landing.status, 200);
	assert.match(landing.body, /RealityLens \| See the bigger picture/);
	const landingFile = await get(frontendPort, '/index.html');
	assert.equal(landingFile.status, 200);

	const auth = await get(frontendPort, '/auth.html');
	assert.equal(auth.status, 200);
	assert.match(auth.body, /Sign in \| RealityLens/);
	const dashboard = await get(frontendPort, '/dashboard.html');
	assert.equal(dashboard.status, 200);
	assert.match(dashboard.body, /RealityLens \| Workspace/);
});

test('development proxy rejects remote or credential-bearing upstream URLs', () => {
	assert.throws(() => localBackendUrl('https://example.com'), /local HTTP backend origin/);
	assert.throws(() => localBackendUrl('http://user:password@127.0.0.1:8000'), /local HTTP backend origin/);
});
