const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

const frontend = path.resolve(__dirname, '..');
const configScript = fs.readFileSync(path.join(frontend, 'scripts/config.js'), 'utf8');

function configuredBase(initialValue) {
	const window = {};
	if (initialValue !== undefined) window.REALITYLENS_API_BASE = initialValue;
	vm.runInNewContext(configScript, { window });
	return window.REALITYLENS_API_BASE;
}

test('API base defaults to same-origin paths and keeps explicit overrides configurable', () => {
	assert.equal(configuredBase(), '');
	assert.equal(configuredBase('https://api.example.test/'), 'https://api.example.test');
});

test('auth and workspace pages load API configuration before request scripts', () => {
	for (const page of ['index.html', 'auth.html', 'dashboard.html']) {
		const html = fs.readFileSync(path.join(frontend, page), 'utf8');
		assert.ok(html.includes('scripts/config.js'));
		if (page === 'auth.html') {
			assert.ok(html.indexOf('scripts/config.js') < html.indexOf('scripts/auth-session.js'));
			assert.ok(html.indexOf('scripts/auth-session.js') < html.indexOf('scripts/auth.js'));
		}
		if (page === 'dashboard.html') {
			assert.ok(html.indexOf('scripts/config.js') < html.indexOf('scripts/dashboard.js'));
			assert.ok(html.indexOf('scripts/auth-session.js') < html.indexOf('scripts/dashboard.js'));
			assert.ok(html.indexOf('scripts/config.js') < html.indexOf('scripts/analysis.js'));
		}
	}
});
