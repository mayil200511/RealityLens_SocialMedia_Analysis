const test = require('node:test');
const assert = require('node:assert/strict');
const { format, render } = require('../scripts/result-summary.js');

test('formats AI summary metadata without changing its explanation text', () => {
	const view = format({
		summary_text: 'RSS metrics are available.\nYouTube metrics are unavailable.\nNo causal claim is made.',
		generation_method: 'ai', status: 'generated',
		model_metadata: { provider: 'openrouter', model: 'liquid/lfm-3-1.7b:free' },
	});
	assert.equal(view.status, 'Generated');
	assert.equal(view.method, 'AI-generated explanation');
	assert.match(view.model, /liquid\/lfm-3-1\.7b:free/);
	assert.match(view.text, /RSS metrics are available/);
});

test('formats rule-based fallback and explains its status', () => {
	const view = format({
		summary_text: 'Sentiment unavailable.\nEngagement unavailable.\nTopics unavailable.\nComparison unavailable.',
		generation_method: 'rule_based', status: 'fallback', fallback_reason: 'rate_limited',
	});
	assert.equal(view.status, 'Fallback');
	assert.equal(view.method, 'Rule-based explanation');
	assert.match(view.detail, /rate limited/);
});

test('AI provider failure is scoped to the summary and preserves other result availability', () => {
	const view = format({
		summary_text: 'Available sentiment results.',
		generation_method: 'rule_based', status: 'fallback', fallback_reason: 'provider_failure',
	});
	assert.match(view.detail, /AI Summary is currently unavailable/);
	assert.match(view.detail, /Other analysis results remain available/);
	assert.equal(view.status, 'Fallback');
});

test('handles older responses with no comparative summary', () => {
	const view = format(undefined);
	assert.equal(view.status, 'Unavailable');
	assert.equal(view.statusKind, 'unavailable');
	assert.match(view.text, /No summary was returned/);
});

test('does not render malformed or unrecognized summary contracts as generated', () => {
	const view = format({ summary_text: '<script>bad</script>', generation_method: 'other', status: 'generated' });
	assert.equal(view.status, 'Unavailable');
	assert.equal(view.method, 'Generation method unavailable');
});

test('renders summary text through the plain-text sink', () => {
	const elements = {
		status: { textContent: '', dataset: {} },
		method: { textContent: '' },
		text: { textContent: '' },
		detail: { textContent: '', hidden: true },
	};
	const payload = {
		summary_text: '<img src=x onerror=alert(1)>',
		generation_method: 'ai', status: 'generated',
		model_metadata: { provider: 'openrouter', model: 'test-model' },
	};
	render(payload, elements);
	assert.equal(elements.text.textContent, payload.summary_text);
	assert.equal(elements.status.textContent, 'Generated');
});
