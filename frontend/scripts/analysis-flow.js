(function exposeAnalysisFlow(root, factory) {
	const api = factory();
	if (typeof module === 'object' && module.exports) module.exports = api;
	else root.RealityLensAnalysisFlow = api;
})(typeof globalThis === 'undefined' ? window : globalThis, function createAnalysisFlow() {
	'use strict';

	const CURRENT_INTERPRETATION_VERSION = '6.2';

	function isCurrentInterpretation(interpretation, query) {
		return Boolean(
			interpretation
			&& interpretation.interpretation_version === CURRENT_INTERPRETATION_VERSION
			&& typeof interpretation.original_query === 'string'
			&& interpretation.original_query.trim() === String(query || '').trim()
			&& Array.isArray(interpretation.subjects)
		);
	}

	function buildConfirmationPayload(interpretation, query, edits) {
		if (!isCurrentInterpretation(interpretation, query)) {
			throw new Error('The query interpretation is missing or out of date. Understand the current question again.');
		}
		return {
			original_query: interpretation.original_query,
			interpretation_version: interpretation.interpretation_version,
			intent: edits.intent,
			subjects: edits.subjects.map(subject => ({
				name: subject.name.trim(),
				subject_type: subject.subject_type,
				aliases: Array.isArray(subject.aliases) ? [...subject.aliases] : [],
				context: subject.context || null,
				aspects: Array.isArray(subject.aspects) ? [...subject.aspects] : [],
			})),
			context: edits.context || null,
			aspects: [...edits.aspects],
			comparison_relationships: [],
			time_period: edits.time_period || null,
		};
	}

	function sameInterpretationSnapshot(saved, confirmed) {
		if (!saved || !confirmed) return false;
		const keys = [
			'original_query', 'intent', 'comparison_relationships', 'context',
			'aspects', 'time_period', 'interpretation_version',
		];
		if (keys.some(key => JSON.stringify(saved[key]) !== JSON.stringify(confirmed[key]))) return false;
		if (!Array.isArray(saved.subjects) || !Array.isArray(confirmed.subjects) || saved.subjects.length !== confirmed.subjects.length) return false;
		return saved.subjects.every((subject, index) => {
			const other = confirmed.subjects[index];
			return ['name', 'subject_type', 'aliases', 'confidence', 'context', 'aspects']
				.every(key => JSON.stringify(subject[key] ?? null) === JSON.stringify(other[key] ?? null));
		});
	}

	function formatServerError(payload, fallback) {
		const base = payload?.error?.message || fallback;
		const details = payload?.error?.details;
		if (!Array.isArray(details) || !details.length) return base;
		const detailText = details.map(item => {
			const rawField = item?.field || (Array.isArray(item?.loc) ? item.loc.join('.') : '');
			const field = String(rawField).replace(/^(body|query|path)\./, '');
			const message = item?.message || item?.msg;
			if (field && message) return `${field}: ${message}`;
			return message || field;
		}).filter(Boolean).slice(0, 5).join('; ');
		return detailText ? `${base} ${detailText}` : base;
	}

	return {
		CURRENT_INTERPRETATION_VERSION,
		isCurrentInterpretation,
		buildConfirmationPayload,
		sameInterpretationSnapshot,
		formatServerError,
	};
});
