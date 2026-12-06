(() => {
	'use strict';

	const fallbackReasons = {
		missing_api_key: 'AI Summary is not configured; the rule-based fallback is shown. Other analysis results remain available.',
		timeout: 'AI Summary timed out; the rule-based fallback is shown. Other analysis results remain available.',
		rate_limited: 'AI Summary was rate limited; the rule-based fallback is shown. Other analysis results remain available.',
		quota_exhausted: 'AI Summary is currently unavailable due to quota; the rule-based fallback is shown. Other analysis results remain available.',
		provider_failure: 'AI Summary is currently unavailable from its provider; the rule-based fallback is shown. Other analysis results remain available.',
		invalid_response: 'The AI summary response could not be validated; the rule-based fallback is shown. Other analysis results remain available.',
		empty_response: 'The AI provider returned no summary; the rule-based fallback is shown. Other analysis results remain available.',
		not_configured: 'AI Summary is not configured; the rule-based fallback is shown. Other analysis results remain available.',
		insufficient_evidence: 'There was not enough available evidence for AI Summary; the rule-based fallback is shown. Other analysis results remain available.',
	};

	function format(summary) {
		const unavailable = {
			status: 'Unavailable', statusKind: 'unavailable',
			method: 'Generation method unavailable',
			text: 'No summary was returned for this result. Source-level metrics and comparison assessments remain available above.',
			detail: '', model: '',
		};
		if (!summary || typeof summary !== 'object' || typeof summary.summary_text !== 'string'
			|| !summary.summary_text.trim()) return unavailable;

		if (summary.generation_method === 'ai' && summary.status === 'generated') {
			const model = summary.model_metadata && typeof summary.model_metadata === 'object'
				&& typeof summary.model_metadata.model === 'string'
				? `Model: ${summary.model_metadata.model}${summary.model_metadata.provider ? ` via ${summary.model_metadata.provider}` : ''}`
				: '';
			return {
				status: 'Generated', statusKind: 'success', method: 'AI-generated explanation',
				text: summary.summary_text, detail: '', model,
			};
		}
		if (summary.generation_method === 'rule_based' && summary.status === 'fallback') {
			return {
				status: 'Fallback', statusKind: 'partial', method: 'Rule-based explanation',
				text: summary.summary_text,
				detail: fallbackReasons[summary.fallback_reason] || 'AI summary was unavailable; showing a rule-based fallback.',
				model: '',
			};
		}
		return unavailable;
	}

	function render(summary, elements) {
		const view = format(summary);
		elements.status.textContent = view.status;
		elements.status.dataset.status = view.statusKind;
		elements.method.textContent = view.method;
		elements.text.textContent = view.text;
		elements.detail.hidden = !view.detail && !view.model;
		elements.detail.textContent = [view.detail, view.model].filter(Boolean).join(' ');
		return view;
	}

	const api = { format, render };
	if (typeof module !== 'undefined' && module.exports) module.exports = api;
	else window.RealityLensResultSummary = api;
})();
