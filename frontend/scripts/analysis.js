(() => {
	'use strict';

	const API_BASE = (window.REALITYLENS_API_BASE || '').replace(/\/+$/, '');
	const analysisFlow = window.RealityLensAnalysisFlow;
	const authSession = window.RealityLensAuthSession;
	const TOKEN_KEY = authSession?.TOKEN_KEY || 'realitylens_access_token';
	const queryForm = document.getElementById('queryForm');
	const queryInput = document.getElementById('queryInput');
	const understandButton = document.getElementById('understandQuery');
	const feedback = document.getElementById('analysisFeedback');
	const editor = document.getElementById('interpretationEditor');
	const intentSelect = document.getElementById('interpretationIntent');
	const subjectList = document.getElementById('subjectList');
	const versionTag = document.getElementById('interpretationVersion');
	const suggestionList = document.getElementById('suggestionList');
	const suggestionEmpty = document.getElementById('suggestionEmpty');
	const dialog = document.getElementById('confirmationDialog');
	const confirmationBody = document.getElementById('confirmationBody');
	const confirmationStatus = document.getElementById('confirmationStatus');
	const confirmButton = document.getElementById('confirmInterpretation');
	const cancelConfirmation = document.getElementById('cancelConfirmation');
	const draftPanel = document.getElementById('draftPanel');
	const draftStatusLabel = document.getElementById('draftStatusLabel');
	const draftStatusMessage = document.getElementById('draftStatusMessage');
	const draftRevision = document.getElementById('draftRevision');
	const draftExpires = document.getElementById('draftExpires');
	const reloadDraftButton = document.getElementById('reloadDraft');
	const saveDraftButton = document.getElementById('saveDraftChanges');
	const startAnalysisButton = document.getElementById('startAnalysis');
	const jobStatusPanel = document.getElementById('jobStatusPanel');
	const jobStatusValue = document.getElementById('jobStatusValue');
	const jobStatusMessage = document.getElementById('jobStatusMessage');
	const jobAttemptCount = document.getElementById('jobAttemptCount');
	const jobUpdatedAt = document.getElementById('jobUpdatedAt');
	const refreshJobStatusButton = document.getElementById('refreshJobStatus');
	const analysisResultsPanel = document.getElementById('analysisResults');
	const resultsStateTitle = document.getElementById('resultsStateTitle');
	const resultsStatusTag = document.getElementById('resultsStatusTag');
	const resultsStateMessage = document.getElementById('resultsStateMessage');
	const retryResultsButton = document.getElementById('retryResults');
	const backToAnalysisButton = document.getElementById('backToAnalysis');
	const resultsConfiguration = document.getElementById('resultsConfiguration');
	const sourceCoverage = document.getElementById('sourceCoverage');
	const sourceResults = document.getElementById('sourceResults');
	const resultComparisonNote = document.getElementById('resultComparisonNote');
	const comparativeSummaryPanel = document.getElementById('comparativeSummaryPanel');
	const comparativeSummaryStatus = document.getElementById('comparativeSummaryStatus');
	const comparativeSummaryMethod = document.getElementById('comparativeSummaryMethod');
	const comparativeSummaryText = document.getElementById('comparativeSummaryText');
	const comparativeSummaryDetail = document.getElementById('comparativeSummaryDetail');
	const selectedSourcesSummary = document.getElementById('selectedSourcesSummary');
	const selectedAnalysesSummary = document.getElementById('selectedAnalysesSummary');
	const progressDialog = document.getElementById('progressDialog');
	const progressQuestion = document.getElementById('progressQuestion');
	const progressStatus = document.getElementById('progressStatus');
	const progressJobId = document.getElementById('progressJobId');
	const progressViewResults = document.getElementById('progressViewResults');
	const progressRetry = document.getElementById('progressRetry');
	const confirmationQuestion = document.getElementById('confirmationQuestion');
	const confirmationSummary = document.getElementById('confirmationSummary');
	const subjectTypes = [
		['product', 'Product'], ['company_or_brand', 'Company or brand'], ['person', 'Person'],
		['event', 'Event'], ['topic', 'Topic'], ['claim', 'Claim'], ['other', 'Other'],
	];
	const intents = [
		['public_opinions', 'Public opinions'], ['product_reviews', 'Product reviews'],
		['event_reviews', 'Event reviews'], ['company_reputation', 'Company reputation'],
		['event_reactions', 'Event reactions'], ['topic_discussions', 'Topic discussions'],
		['claim_evaluation', 'Claim evaluation'], ['comparison', 'Comparison'],
		['general_information', 'General information'], ['unknown', 'Unspecified'],
	];
	const analysisLabels = {
		sentiment_analysis: 'Sentiment', engagement_analysis: 'Engagement',
		keyword_extraction: 'Keyword extraction', topic_identification: 'Topic identification',
		aspect_based_sentiment: 'Aspect-based sentiment', emotion_analysis: 'Emotion analysis',
		trend_analysis: 'Trend analysis', text_similarity: 'Text similarity',
		multilingual_sentiment_analysis: 'Advanced multilingual sentiment analysis (Indic 36M)',
	};
	let interpretation = null;
	let confirmedInterpretation = null;
	let currentDraft = null;
	let currentJobId = null;
	let currentJobTerminal = false;
	let currentJobConfiguration = null;
	let draftDirty = false;
	let draftSaving = false;
	let draftStarting = false;
	let conflictNeedsReload = false;
	let jobPollTimer = null;
	let jobStatusRequest = null;
	let lastReviewTrigger = null;
	let understandingRequestId = 0;
	let pendingUnderstandingQuery = null;
	let confirmationInFlight = false;
	let draftCreationPending = false;
	let startAttempted = false;

	// Keep the established interpretation fields and configuration controls as the
	// single editable source of truth, but host them inside the review dialog.
	if (confirmationBody && editor && editor.parentElement !== confirmationBody) {
		confirmationBody.append(editor);
	}
	if (editor) editor.hidden = true;
	function updateSelectionSummary() {
		if (!selectedSourcesSummary || !selectedAnalysesSummary) return;
		selectedSourcesSummary.textContent = selectedLabels('input[name="source"]:checked', { youtube: 'YouTube', news_rss: 'News RSS' }).join(' · ') || 'No sources selected';
		const labels = {
			sentiment_analysis: 'Sentiment', engagement_analysis: 'Engagement', topic_analysis: 'Topic',
			aspect_based_sentiment: 'Aspect sentiment', trend_analysis: 'Trends',
			multilingual_sentiment_analysis: 'Indic 36M multilingual sentiment',
		};
		selectedAnalysesSummary.textContent = selectedLabels('input[name="analysis"]:checked', labels).join(' · ') || 'No analyses selected';
	}

	function updateConfirmationReadiness() {
		if (!analysisFlow.isCurrentInterpretation(interpretation, queryInput.value) || currentDraft) return;
		const validation = validateChoices(collectInterpretation());
		confirmButton.disabled = Boolean(validation) || confirmationInFlight;
		confirmationStatus.textContent = validation
			? `Complete these choices before confirming: ${validation}`
			: 'Review and edit the interpretation and selections before starting.';
	}
	updateSelectionSummary();

	function showFeedback(message, kind = 'info') {
		feedback.textContent = message;
		feedback.dataset.kind = kind;
		feedback.hidden = false;
	}

	function clearFeedback() {
		feedback.hidden = true;
		feedback.textContent = '';
		delete feedback.dataset.kind;
	}

	function serverError(payload, fallback) {
		return analysisFlow.formatServerError(payload, fallback);
	}

	async function apiRequest(path, method, body = undefined) {
		const token = authSession?.getAccessToken() || sessionStorage.getItem(TOKEN_KEY);
		if (!token && !authSession?.fetchAuthenticated) {
			window.location.replace('auth.html');
			throw new Error('Your session has expired. Sign in again to continue.');
		}
		let response;
		try {
			const headers = { 'Accept': 'application/json' };
			if (!authSession?.fetchAuthenticated && token) headers.Authorization = `Bearer ${token}`;
			const options = { method, headers };
			if (body !== undefined) {
				headers['Content-Type'] = 'application/json';
				options.body = JSON.stringify(body);
			}
			response = authSession?.fetchAuthenticated
				? await authSession.fetchAuthenticated(`${API_BASE}/api/v1/${path}`, options)
				: await fetch(`${API_BASE}/api/v1/${path}`, { ...options, credentials: 'include' });
		} catch (_error) {
			throw new Error('RealityLens could not be reached. Check your connection and try again.');
		}
		let payload;
		try { payload = await response.json(); }
		catch (_error) { throw new Error('RealityLens returned an unreadable response. Please try again.'); }
		if (!response.ok) {
			const error = new Error(serverError(payload, 'The request could not be completed. Please try again.'));
			error.status = response.status;
			error.code = payload?.error?.code;
			throw error;
		}
		if (!payload || typeof payload.data !== 'object' || payload.data === null) {
			throw new Error('RealityLens returned an unexpected response. Please try again.');
		}
		return payload.data;
	}

	const post = (path, body) => apiRequest(path, 'POST', body);
	const get = path => apiRequest(path, 'GET');
	const put = (path, body) => apiRequest(path, 'PUT', body);

	function fillSelect(select, options, selected) {
		select.replaceChildren();
		for (const [value, label] of options) {
			const option = document.createElement('option');
			option.value = value;
			option.textContent = label;
			select.append(option);
		}
		select.value = selected;
	}

	function makeField(labelText, fieldName, value, type = 'text', maxLength = null) {
		const wrapper = document.createElement('div');
		wrapper.className = 'subject-field';
		const id = `subject-${subjectList.children.length}-${fieldName}`;
		const label = document.createElement('label');
		label.htmlFor = id;
		label.textContent = labelText;
		let field;
		if (fieldName === 'subject_type') {
			field = document.createElement('select');
			field.dataset.field = fieldName;
			fillSelect(field, subjectTypes, value || 'other');
		} else if (fieldName === 'aspects') {
			field = document.createElement('textarea');
			field.rows = 2;
			field.value = Array.isArray(value) ? value.join('\n') : '';
			field.placeholder = 'One aspect per line';
			field.maxLength = 1000;
			field.dataset.field = fieldName;
		} else {
			field = document.createElement('input');
			field.type = type;
			field.value = value || '';
			field.maxLength = maxLength || 500;
			field.dataset.field = fieldName;
			field.required = fieldName === 'name';
			field.placeholder = fieldName === 'name' ? 'Subject name' : 'Optional context';
		}
		field.id = id;
		wrapper.append(label, field);
		return wrapper;
	}

	function renderSubjects(subjects) {
		subjectList.replaceChildren();
		if (!subjects.length) {
			const empty = document.createElement('p');
			empty.className = 'subject-empty';
			empty.textContent = 'No subjects were detected. Add at least one confirmed subject before continuing.';
			subjectList.append(empty);
		}
		for (const [index, subject] of subjects.entries()) {
			const card = document.createElement('fieldset');
			card.className = 'subject-card';
			card.dataset.subject = 'true';
			card.dataset.aliasesSubjectName = subject.name;
			card.dataset.aliases = JSON.stringify(Array.isArray(subject.aliases) ? subject.aliases : []);
			const legend = document.createElement('legend');
			legend.textContent = `Subject ${index + 1}`;
			const remove = document.createElement('button');
			remove.type = 'button';
			remove.className = 'remove-subject';
			remove.textContent = 'Remove';
			remove.setAttribute('aria-label', `Remove subject ${index + 1}`);
			remove.addEventListener('click', () => {
				card.remove();
				renumberSubjects();
				clearFeedback();
			});
			const fields = document.createElement('div');
			fields.className = 'subject-fields';
			fields.append(
				makeField('Subject name', 'name', subject.name, 'text', 200),
				makeField('Subject type', 'subject_type', subject.subject_type),
				makeField('Context', 'context', subject.context, 'text', 500),
				makeField('Aspects', 'aspects', subject.aspects),
			);
			card.append(legend, remove, fields);
			subjectList.append(card);
		}
		updateSubjectControl();
	}

	function renumberSubjects() {
		const cards = [...subjectList.querySelectorAll('[data-subject]')];
		for (const [index, card] of cards.entries()) {
			card.querySelector('legend').textContent = `Subject ${index + 1}`;
			card.querySelector('.remove-subject').setAttribute('aria-label', `Remove subject ${index + 1}`);
		}
		if (!cards.length) {
			const empty = document.createElement('p');
			empty.className = 'subject-empty';
			empty.textContent = 'No subjects are selected. Add at least one confirmed subject before continuing.';
			subjectList.append(empty);
		}
		updateSubjectControl();
	}

	function updateSubjectControl() {
		document.getElementById('addSubject').disabled = subjectList.querySelectorAll('[data-subject]').length >= 20;
	}

	function appendSubject(subject = { name: '', subject_type: 'other', context: null, aspects: [] }) {
		const existing = [...subjectList.querySelectorAll('[data-subject]')].map(card => ({
			name: card.querySelector('[data-field="name"]').value,
			subject_type: card.querySelector('[data-field="subject_type"]').value,
			aliases: card.dataset.aliasesSubjectName === card.querySelector('[data-field="name"]').value.trim() ? JSON.parse(card.dataset.aliases || '[]') : [],
			context: card.querySelector('[data-field="context"]').value,
			aspects: card.querySelector('[data-field="aspects"]').value.split('\n').map(x => x.trim()).filter(Boolean),
		}));
		existing.push(subject);
		renderSubjects(existing);
		const name = subjectList.querySelectorAll('[data-field="name"]');
		name[name.length - 1].focus();
	}

	function renderRecommendations(recommendations) {
		suggestionList.replaceChildren();
		for (const recommendation of recommendations) {
			const item = document.createElement('li');
			const title = document.createElement('b');
			const reason = document.createElement('span');
			title.textContent = analysisLabels[recommendation.analysis] || recommendation.analysis;
			reason.textContent = typeof recommendation.rationale === 'string' ? recommendation.rationale : '';
			item.append(title, reason);
			suggestionList.append(item);
		}
		suggestionEmpty.hidden = recommendations.length > 0;
	}

	function renderInterpretation(data) {
		if (typeof data.original_query !== 'string' || typeof data.intent !== 'string' || !Array.isArray(data.subjects) || typeof data.interpretation_version !== 'string') {
			throw new Error('The query-understanding response did not match the supported interpretation contract.');
		}
		if (!analysisFlow.isCurrentInterpretation(data, queryInput.value)) {
			throw new Error('The query interpretation is stale. Understand the current question again.');
		}
		interpretation = data;
		queryInput.value = data.original_query;
		fillSelect(intentSelect, intents, data.intent);
		renderSubjects(data.subjects);
		document.getElementById('interpretationContext').value = data.context || '';
		document.getElementById('interpretationTime').value = data.time_period || '';
		document.getElementById('interpretationAspects').value = Array.isArray(data.aspects) ? data.aspects.join('\n') : '';
		versionTag.textContent = `Interpretation v${data.interpretation_version}`;
		renderRecommendations(Array.isArray(data.recommended_analyses) ? data.recommended_analyses : []);
		editor.hidden = false;
		if (data.clarification_required) {
			const questions = Array.isArray(data.clarification_questions) ? data.clarification_questions.filter(Boolean) : [];
			showFeedback(questions.length ? `Please review these clarification points: ${questions.join(' ')}` : 'The interpretation needs clarification. Review and edit the fields before confirmation.', 'warning');
		} else {
			showFeedback('Review the detected subjects and details. Suggested analyses are not selected automatically.', 'success');
		}
		document.getElementById('interpretationIntent').focus();
	}

	function parseLines(text) {
		return text.split('\n').map(item => item.trim()).filter(Boolean);
	}

	function collectInterpretation() {
		const cards = [...subjectList.querySelectorAll('[data-subject]')];
		const subjects = cards.map(card => ({
			name: card.querySelector('[data-field="name"]').value.trim(),
			subject_type: card.querySelector('[data-field="subject_type"]').value,
			aliases: card.dataset.aliasesSubjectName === card.querySelector('[data-field="name"]').value.trim() ? JSON.parse(card.dataset.aliases || '[]') : [],
			context: card.querySelector('[data-field="context"]').value.trim() || null,
			aspects: parseLines(card.querySelector('[data-field="aspects"]').value),
		}));
		return analysisFlow.buildConfirmationPayload(interpretation, queryInput.value, {
			intent: intentSelect.value,
			subjects,
			context: document.getElementById('interpretationContext').value.trim() || null,
			aspects: parseLines(document.getElementById('interpretationAspects').value),
			time_period: document.getElementById('interpretationTime').value.trim() || null,
		});
	}

	function validateChoices(payload) {
		if (!payload.original_query || payload.original_query.length > 1000) return 'Enter a research question with 1–1,000 characters.';
		if (!payload.intent || payload.intent === 'unknown') return 'Choose a specific intent before confirming.';
		if (!payload.subjects.length) return 'Add at least one confirmed subject.';
		if (payload.subjects.length > 20) return 'A maximum of 20 subjects is supported by this API contract.';
		if (payload.subjects.some(subject => !subject.name)) return 'Every subject needs a name.';
		if (payload.subjects.some(subject => subject.aspects.length > 20)) return 'Each subject can have up to 20 aspects.';
		if (payload.aspects.length > 20) return 'Overall interpretation can have up to 20 aspects.';
		const names = payload.subjects.map(subject => subject.name.toLocaleLowerCase());
		if (new Set(names).size !== names.length) return 'Subject names must be unique.';
		if (payload.intent === 'comparison' && payload.subjects.length < 2) return 'A comparison needs at least two confirmed subjects.';
		const selectedSources = [...document.querySelectorAll('input[name="source"]:checked')].map(input => input.value);
		if (!selectedSources.includes('youtube') || !selectedSources.includes('news_rss')) return 'The current comparison configuration requires both YouTube and News RSS.';
		return '';
	}

	function selectedLabels(selector, labels) {
		return [...document.querySelectorAll(selector)].filter(input => input.checked).map(input => labels[input.value] || input.value);
	}

	function appendSummaryLine(label, value) {
		const row = document.createElement('div');
		row.className = 'summary-row';
		const key = document.createElement('b');
		const text = document.createElement('span');
		key.textContent = label;
		text.textContent = value;
		row.append(key, text);
		(confirmationSummary || confirmationBody).append(row);
	}

	function populateConfirmation(payload) {
		confirmationQuestion.textContent = `Research question: ${payload.original_query}`;
		const limitation = document.getElementById('confirmationLimitation');
		if (limitation) limitation.textContent = 'Wikipedia is background context only. YouTube collection still requires verified approval.';
		if (confirmationSummary) confirmationSummary.replaceChildren();
		const intentLabel = intents.find(([value]) => value === payload.intent)?.[1] || payload.intent;
		appendSummaryLine('Intent', intentLabel);
		appendSummaryLine('Subjects', payload.subjects.map(subject => {
			const subjectType = subjectTypes.find(([value]) => value === subject.subject_type)?.[1] || subject.subject_type;
			const parts = [`${subject.name} (${subjectType})`];
			if (subject.context) parts.push(`context: ${subject.context}`);
			if (subject.aspects?.length) parts.push(`aspects: ${subject.aspects.join(', ')}`);
			return parts.join('; ');
		}).join(' · ') || 'None');
		appendSummaryLine('Overall context', payload.context || 'None provided');
		appendSummaryLine('Overall aspects', payload.aspects?.length ? payload.aspects.join(', ') : 'None provided');
		appendSummaryLine('Time period', payload.time_period || 'Not specified');
		const sourceNames = selectedLabels('input[name="source"]:checked', { youtube: 'YouTube', news_rss: 'News RSS' });
		appendSummaryLine('Selected sources', sourceNames.length ? sourceNames.join(', ') : 'None');
		const selectedAnalyses = selectedLabels('input[name="analysis"]:checked', {
			sentiment_analysis: 'Sentiment',
			engagement_analysis: 'Engagement',
			topic_analysis: 'Topic analysis',
			aspect_based_sentiment: 'Aspect-based sentiment',
			trend_analysis: 'Trend analysis',
			multilingual_sentiment_analysis: 'Advanced multilingual sentiment analysis (Indic 36M)',
		});
		appendSummaryLine('Selected analyses', selectedAnalyses.length ? selectedAnalyses.join(', ') : 'None');
		if (document.getElementById('wikipediaContext')?.checked) {
			appendSummaryLine('Relevant limitation', 'Wikipedia is background context only and is not a comparison source.');
		}
		appendSummaryLine('YouTube limitation', 'YouTube collection remains subject to verified policy approval.');
		updateSelectionSummary();
	}

	function confirmedSnapshot(data) {
		return {
			original_query: data.original_query,
			intent: data.intent,
			subjects: data.subjects.map(subject => ({
				name: subject.name,
				subject_type: subject.subject_type,
				aliases: subject.aliases || [],
				confidence: subject.confidence,
				context: subject.context,
				aspects: subject.aspects || [],
			})),
			comparison_relationships: data.comparison_relationships || [],
			context: data.context,
			aspects: data.aspects || [],
			time_period: data.time_period,
			interpretation_version: data.interpretation_version,
		};
	}

	function selectionConfiguration() {
		const checked = new Set([...document.querySelectorAll('input[name="analysis"]:checked')].map(input => input.value));
		return {
			sentiment_enabled: checked.has('sentiment_analysis'),
			engagement_enabled: checked.has('engagement_analysis'),
			optional_analyses: ['topic_analysis', 'aspect_based_sentiment', 'trend_analysis', 'multilingual_sentiment_analysis'].filter(value => checked.has(value)),
		};
	}

	function sourceConfiguration() {
		return {
			youtube_required: true,
			news_rss_required: true,
			wikipedia_background_context: document.getElementById('wikipediaContext').checked,
		};
	}

	function buildDraftConfiguration(samplingPreferences = null) {
		if (!confirmedInterpretation) throw new Error('Confirm the interpretation before saving a draft.');
		const configuration = {
			configuration_version: 1,
			interpretation: confirmedSnapshot(confirmedInterpretation),
			sources: sourceConfiguration(),
			analyses: selectionConfiguration(),
		};
		if (samplingPreferences || currentDraft) {
			const sampling = samplingPreferences || currentDraft?.configuration?.youtube_sampling;
			if (!sampling) throw new Error('Sampling preferences are unavailable. Reload the settings or draft before continuing.');
			configuration.youtube_sampling = {
				max_relevant_videos: sampling.max_relevant_videos,
				comments_per_video: sampling.comments_per_video,
				max_target_comments: sampling.max_target_comments,
			};
		}
		return configuration;
	}

	function setInterpretationLocked(locked) {
		queryInput.disabled = locked;
		understandButton.disabled = locked;
		for (const field of editor.querySelectorAll('#interpretationIntent, #interpretationContext, #interpretationTime, #interpretationAspects, .subject-card input, .subject-card textarea, .subject-card select, .remove-subject')) {
			field.disabled = locked;
		}
		document.getElementById('addSubject').disabled = locked || subjectList.querySelectorAll('[data-subject]').length >= 20;
	}

	function formatDate(value) {
		if (!value) return 'Not available';
		const date = new Date(value);
		return Number.isNaN(date.valueOf()) ? 'Not available' : new Intl.DateTimeFormat(undefined, { dateStyle: 'medium', timeStyle: 'short' }).format(date);
	}

	function syncDraftPanel(message = '') {
		draftPanel.hidden = !currentDraft && !currentJobId;
		if (currentDraft) {
			draftStatusLabel.textContent = draftDirty ? 'Unsaved changes' : 'Draft saved';
			draftRevision.textContent = `Revision ${currentDraft.revision}`;
			draftExpires.textContent = `Expires ${formatDate(currentDraft.expires_at)}`;
		}
		if (message) draftStatusMessage.textContent = message;
		saveDraftButton.hidden = !currentDraft || !draftDirty || Boolean(currentJobId);
		saveDraftButton.disabled = draftSaving || conflictNeedsReload;
		reloadDraftButton.hidden = !conflictNeedsReload;
		startAnalysisButton.hidden = Boolean(currentJobId);
		startAnalysisButton.disabled = !currentDraft || draftDirty || draftSaving || draftStarting || conflictNeedsReload;
		if (currentDraft) confirmButton.disabled = confirmationInFlight || draftDirty || draftSaving || draftStarting || conflictNeedsReload;
		if (currentJobId) {
			draftStatusLabel.textContent = 'Analysis started';
			draftRevision.textContent = '';
			draftExpires.textContent = '';
		}
	}

	function setDraftDirty(value = true) {
		if (!currentDraft || currentJobId) return;
		draftDirty = value;
		syncDraftPanel(value ? 'Configuration changes are not saved yet.' : 'All selected sources and analyses are saved in this draft.');
	}

	function applyDraftConfiguration(draft) {
		currentDraft = draft;
		confirmedInterpretation = draft.configuration.interpretation;
		const sourceValues = new Set(['youtube', 'news_rss']);
		for (const input of document.querySelectorAll('input[name="source"]')) input.checked = sourceValues.has(input.value);
		document.getElementById('wikipediaContext').checked = Boolean(draft.configuration.sources.wikipedia_background_context);
		const analyses = draft.configuration.analyses;
		const chosen = new Set(analyses.optional_analyses || []);
		if (analyses.sentiment_enabled) chosen.add('sentiment_analysis');
		if (analyses.engagement_enabled) chosen.add('engagement_analysis');
		for (const input of document.querySelectorAll('input[name="analysis"]')) input.checked = chosen.has(input.value);
		draftDirty = false;
		conflictNeedsReload = false;
		setInterpretationLocked(true);
		syncDraftPanel(`Draft saved. Your selected sources and analyses are revision ${draft.revision}.`);
	}

	async function createDraft() {
		const settings = await get('users/me/settings');
		const sampling = settings?.preferences?.youtube_sampling;
		if (!sampling || !['max_relevant_videos', 'comments_per_video', 'max_target_comments'].every(key => Number.isInteger(sampling[key]))) {
			throw new Error('Saved YouTube sampling preferences were not available, so a complete draft could not be created.');
		}
		const created = await post('analysis-drafts', { configuration: buildDraftConfiguration(sampling) });
		if (!created || typeof created.id !== 'string' || typeof created.revision !== 'number' || !created.configuration?.youtube_sampling) {
			throw new Error('The draft response did not include its id, revision and complete configuration.');
		}
		if (!analysisFlow.sameInterpretationSnapshot(
			created.configuration.interpretation, confirmedSnapshot(confirmedInterpretation)
		)) {
			throw new Error('The saved draft did not match the server-confirmed interpretation.');
		}
		applyDraftConfiguration(created);
		return created;
	}

	async function loadLatestDraft() {
		if (!currentDraft) return;
		reloadDraftButton.disabled = true;
		draftStatusMessage.textContent = 'Loading the current saved draft…';
		try {
			const latest = await get(`analysis-drafts/${encodeURIComponent(currentDraft.id)}`);
			if (!latest?.configuration || typeof latest.revision !== 'number') throw new Error('The latest draft response was incomplete.');
			applyDraftConfiguration(latest);
			confirmationStatus.textContent = `Latest draft revision ${latest.revision} loaded. Review the saved configuration, then start it.`;
			confirmButton.hidden = false;
			confirmButton.disabled = false;
			confirmButton.textContent = 'Start Analysis';
		} catch (error) {
			draftStatusLabel.textContent = error.code === 'analysis_draft_expired' ? 'Draft expired' : error.code === 'analysis_draft_consumed' ? 'Draft already started' : 'Reload required';
			draftStatusMessage.textContent = error.message || 'The current draft could not be loaded.';
			conflictNeedsReload = true;
			syncDraftPanel();
		} finally {
			reloadDraftButton.disabled = false;
		}
	}

	async function saveDraftChanges() {
		if (!currentDraft || !draftDirty || draftSaving) return;
		const validationMessage = validateChoices(collectInterpretation());
		if (validationMessage) { showFeedback(validationMessage, 'error'); return; }
		draftSaving = true;
		saveDraftButton.disabled = true;
		startAnalysisButton.disabled = true;
		try {
			const updated = await put(`analysis-drafts/${encodeURIComponent(currentDraft.id)}`, {
				expected_revision: currentDraft.revision,
				configuration: buildDraftConfiguration(),
			});
			if (typeof updated.revision !== 'number' || updated.revision <= currentDraft.revision) {
				throw new Error('The draft update did not return a newer revision. Reload the draft before continuing.');
			}
			applyDraftConfiguration(updated);
			showFeedback('Draft selections saved.', 'success');
		} catch (error) {
			if (error.code === 'analysis_draft_revision_conflict') {
				conflictNeedsReload = true;
				draftStatusLabel.textContent = 'Revision conflict';
				draftStatusMessage.textContent = 'The draft changed elsewhere. Reload its current revision before saving or starting; no changes were overwritten.';
			} else if (error.code === 'analysis_draft_expired' || error.code === 'analysis_draft_consumed') {
				conflictNeedsReload = true;
				draftStatusLabel.textContent = error.code === 'analysis_draft_expired' ? 'Draft expired' : 'Draft already started';
				draftStatusMessage.textContent = error.message;
			} else {
				draftStatusMessage.textContent = error.message || 'Draft changes could not be saved.';
			}
		} finally {
			draftSaving = false;
		saveDraftButton.disabled = conflictNeedsReload;
			syncDraftPanel();
		}
	}

	function addResultMetric(container, label, value) {
		const row = document.createElement('div');
		row.className = 'metric-row';
		const key = document.createElement('dt');
		key.textContent = label;
		const output = document.createElement('dd');
		output.textContent = value === null || value === undefined ? 'Unavailable' : String(value);
		row.append(key, output);
		container.append(row);
	}

	function addResultText(container, tag, className, text) {
		const element = document.createElement(tag);
		if (className) element.className = className;
		element.textContent = text;
		container.append(element);
		return element;
	}

	function displayNumber(value, style = 'count') {
		if (typeof value !== 'number' || !Number.isFinite(value)) return 'Unavailable';
		if (style === 'share') return `${(value * 100).toFixed(1)}%`;
		if (style === 'rate') return `${value.toFixed(2)} per 100 views`;
		return Number.isInteger(value) ? value.toLocaleString() : value.toLocaleString(undefined, { maximumFractionDigits: 2 });
	}

	function analysisTitle(result) {
		const names = {
			sentiment_analysis: 'Sentiment', sentiment: 'Sentiment',
			engagement_analysis: 'Engagement', engagement: 'Engagement',
			topic_analysis: 'Topic analysis', topic: 'Topic analysis',
			aspect_based_sentiment: 'Aspect-based sentiment', trend_analysis: 'Trend analysis',
			multilingual_sentiment_analysis: 'Advanced multilingual sentiment (Indic 36M)',
			coverage_analysis: 'Source coverage',
		};
		return names[result.analysis] || result.result_type?.replaceAll('_', ' ') || 'Analysis';
	}

	function sourceOutcomeMessage(outcome) {
		const codes = outcome?.error_codes || [];
		if (codes.includes('policy_blocked')) return 'This analysis is unavailable due to source usage restrictions.';
		if (outcome?.status === 'failed' || outcome?.status === 'unavailable') return 'This source is currently unavailable.';
		if (outcome?.records_used === 0 && outcome?.records_seen === 0) return 'No data available for this query.';
		if (outcome?.status === 'partial') return 'Some source records could not be collected; available results are shown.';
		return '';
	}

	function analysisAvailabilityMessage(result, status) {
		const limitations = result.metadata?.limitations || [];
		if (result.unavailable_reason === 'rss_feeds_do_not_provide_audience_engagement_metrics') {
			return 'RSS feeds do not provide audience engagement metrics.';
		}
		if (limitations.includes('metrics_not_provided_by_source')) {
			return 'This source does not provide this analysis metric.';
		}
		if (status === 'blocked' || limitations.includes('youtube_policy_not_verified')) {
			return 'This analysis is unavailable due to source usage restrictions.';
		}
		if (limitations.includes('small_sample')) return 'Insufficient data to generate reliable results.';
		if (status === 'failed') return 'This analysis could not be completed due to a processing error.';
		if (status === 'partial') return 'This module completed with partial coverage; available results are shown.';
		if (status === 'unavailable') {
			if (result.result_type?.includes('aspect_sentiment')) return 'No aspect sentiment observations are available.';
			if (limitations.includes('source_coverage_incomplete')) return 'This source is currently unavailable.';
			return 'No data available for this query.';
		}
		return '';
	}

	function renderSavedConfiguration(configuration) {
		resultsConfiguration.replaceChildren();
		if (!configuration?.interpretation || !configuration?.analyses) {
			resultsConfiguration.hidden = true;
			return;
		}
		resultsConfiguration.hidden = false;
		const interpretationData = configuration.interpretation;
		const subjectDetails = Array.isArray(interpretationData.subjects)
			? interpretationData.subjects.map(subject => {
				const details = [subject.name, subject.subject_type].filter(Boolean).join(' · ');
				const aliases = Array.isArray(subject.aliases) && subject.aliases.length ? `; aliases: ${subject.aliases.join(', ')}` : '';
				const context = subject.context ? `; context: ${subject.context}` : '';
				return `${details}${aliases}${context}`;
			}).filter(Boolean).join('; ')
			: '';
		addResultText(resultsConfiguration, 'strong', '', 'Saved configuration');
		addResultText(resultsConfiguration, 'span', '', `Query: ${interpretationData.original_query || 'Unavailable'}`);
		addResultText(resultsConfiguration, 'span', '', `Interpretation version: ${interpretationData.interpretation_version || 'Unavailable'}`);
		addResultText(resultsConfiguration, 'span', '', `Subjects: ${subjectDetails || 'Unavailable'}`);
		const sourceNames = [];
		if (configuration.sources?.youtube_required) sourceNames.push('YouTube');
		if (configuration.sources?.news_rss_required) sourceNames.push('News RSS');
		if (configuration.sources?.wikipedia_background_context) sourceNames.push('Wikipedia background context');
		addResultText(resultsConfiguration, 'span', '', `Selected sources: ${sourceNames.length ? sourceNames.join(', ') : 'Unavailable'}`);
		const selections = [];
		if (configuration.analyses.sentiment_enabled) selections.push('Sentiment');
		if (configuration.analyses.engagement_enabled) selections.push('Engagement');
		const labels = { topic_analysis: 'Topic analysis', aspect_based_sentiment: 'Aspect-based sentiment', trend_analysis: 'Trend analysis', multilingual_sentiment_analysis: 'Advanced multilingual sentiment (Indic 36M)' };
		for (const name of configuration.analyses.optional_analyses || []) selections.push(labels[name] || name);
		addResultText(resultsConfiguration, 'span', '', `Selected analyses: ${selections.length ? selections.join(', ') : 'None'}`);
	}

	function renderSourceCoverage(outcomes, selectedSources = []) {
		sourceCoverage.replaceChildren();
		const sources = [
			['youtube', 'YouTube'], ['news_rss', 'News RSS'], ['wikipedia', 'Wikipedia background'],
		];
		const selected = new Set(selectedSources);
		for (const [key, title] of sources) {
			const outcome = outcomes?.[key];
			const card = document.createElement('article');
			card.className = 'source-coverage-card';
			addResultText(card, 'h3', '', title);
			const enabled = selected.has(key) || Boolean(outcome);
			if (!enabled) {
				addResultText(card, 'span', 'result-status', 'disabled');
				addResultText(card, 'p', '', 'Source was not selected for this job.');
			} else if (!outcome) {
				addResultText(card, 'span', 'result-status', 'unavailable');
				addResultText(card, 'p', '', 'No source outcome was returned.');
			} else {
				addResultText(card, 'span', 'result-status', String(outcome.status || 'unavailable').replaceAll('_', ' '));
				addResultText(card, 'p', '', `Records seen: ${displayNumber(outcome.records_seen)} · Records used: ${displayNumber(outcome.records_used)}`);
				const message = sourceOutcomeMessage(outcome);
				if (message) addResultText(card, 'p', 'availability-message', message);
				if (Array.isArray(outcome.error_codes) && outcome.error_codes.length) {
					addResultText(card, 'p', '', `Collection notes: ${outcome.error_codes.map(code => String(code).replaceAll('_', ' ')).join(', ')}`);
				}
			}
			sourceCoverage.append(card);
		}
	}

	function addSentimentMetrics(list, distribution) {
		if (!distribution) {
			addResultMetric(list, 'Sentiment distribution', null);
			return;
		}
		for (const label of ['positive', 'neutral', 'negative']) {
			addResultMetric(list, `${label[0].toUpperCase()}${label.slice(1)} count`, displayNumber(distribution[`${label}_count`]));
			addResultMetric(list, `${label[0].toUpperCase()}${label.slice(1)} share`, displayNumber(distribution[`${label}_share`], 'share'));
		}
	}

	function chartElement(tagName) {
		return document.createElementNS
			? document.createElementNS('http://www.w3.org/2000/svg', tagName)
			: document.createElement(tagName);
	}

	function chartText(svg, x, y, text, className) {
		const node = chartElement('text');
		node.setAttribute('x', String(x));
		node.setAttribute('y', String(y));
		if (className) node.setAttribute('class', className);
		node.textContent = text;
		svg.append(node);
	}

	function chartPercent(value) {
		return typeof value === 'number' && Number.isFinite(value) && value >= 0 && value <= 100
			? value : null;
	}

	function renderBarChart(container, title, rows, ariaLabel) {
		if (!rows.length) return;
		const figure = document.createElement('figure');
		figure.className = 'result-chart-figure';
		addResultText(figure, 'figcaption', '', title);
		const height = Math.max(62, rows.length * 27 + 12);
		const svg = chartElement('svg');
		svg.setAttribute('viewBox', `0 0 520 ${height}`);
		svg.setAttribute('role', 'img');
		svg.setAttribute('aria-label', ariaLabel);
		svg.setAttribute('preserveAspectRatio', 'xMinYMin meet');
		for (const [index, row] of rows.entries()) {
			const y = index * 27 + 18;
			chartText(svg, 0, y, row.label, 'result-chart-label');
			const percent = chartPercent(row.percentage);
			if (percent === null) {
				chartText(svg, 120, y, 'Unavailable', 'result-chart-value');
				continue;
			}
			const bar = chartElement('rect');
			bar.setAttribute('x', '122');
			bar.setAttribute('y', String(y - 11));
			bar.setAttribute('width', String(percent * 3.15));
			bar.setAttribute('height', '15');
			bar.setAttribute('rx', '4');
			bar.setAttribute('class', `result-chart-bar result-chart-${row.color || 'default'}`);
			bar.setAttribute('aria-label', `${row.label}: ${percent.toFixed(1)} percent`);
			svg.append(bar);
			chartText(svg, String(130 + percent * 3.15), y, `${percent.toFixed(1)}%`, 'result-chart-value');
		}
		figure.append(svg);
		container.append(figure);
	}

	function chartCategories(result) {
		if (Array.isArray(result.chart_distribution?.categories)) {
			return result.chart_distribution.categories.map(item => ({
				label: item.label, count: item.count, percentage: chartPercent(item.percentage),
			}));
		}
		const distribution = result.distribution;
		if (!distribution) return [];
		return ['positive', 'negative', 'neutral'].map(label => ({
			label,
			count: distribution[`${label}_count`],
			percentage: typeof distribution[`${label}_share`] === 'number'
				? distribution[`${label}_share`] * 100 : null,
		}));
	}

	function renderSentimentCharts(container, result) {
		const categories = chartCategories(result);
		if (categories.length) {
			const colors = { positive: 'positive', negative: 'negative', neutral: 'neutral' };
			renderBarChart(container, 'Sentiment distribution', categories.map(item => ({
				...item, label: `${item.label[0].toUpperCase()}${item.label.slice(1)} · ${displayNumber(item.count)}`,
				color: colors[item.label],
			})), 'Sentiment percentages among successfully scored comments');
			addResultMetric(container, 'Scored-comment denominator', displayNumber(result.chart_distribution?.denominator ?? result.metadata?.sample_count));
		} else {
			addResultText(container, 'p', 'empty-results', 'No comments were successfully scored; sentiment charts are unavailable.');
		}
		const videoRows = [];
		for (const video of result.per_video || []) for (const item of video.distribution?.categories || []) {
			videoRows.push({
				label: `${video.video_id} · ${item.label}`,
				percentage: item.percentage,
				color: item.label,
			});
		}
		if (videoRows.length) renderBarChart(container, 'Per-video sentiment comparison', videoRows,
			'Sentiment percentages by video among successfully scored comments');
	}

	function renderCommentProcessing(container, summary) {
		if (!summary) {
			addResultMetric(container, 'Comment processing summary', 'Unavailable');
			return;
		}
		const relevance = summary.relevance_counts || {};
		const relevant = Number(relevance.direct || 0) + Number(relevance.contextual || 0);
		addResultMetric(container, 'Collected comments', displayNumber(summary.records_seen));
		addResultMetric(container, 'Relevant comments (direct + contextual)', displayNumber(relevant));
		addResultMetric(container, 'Uncertain comments', displayNumber(summary.uncertain_count));
		addResultMetric(container, 'Excluded comments', displayNumber(summary.excluded_count));
		addResultMetric(container, 'Unsupported comments', displayNumber(summary.unsupported_count));
		addResultMetric(container, 'Failed scoring', displayNumber(summary.failed_count));
		addResultMetric(container, 'Unscored records without trace', displayNumber(summary.unscored_count));
		addResultMetric(container, 'Successfully scored comments', displayNumber(summary.scored_count));
		for (const key of ['direct', 'contextual', 'uncertain', 'irrelevant']) {
			addResultMetric(container, `Relevance ${key}`, displayNumber(relevance[key]));
		}
		for (const item of summary.exclusion_counts || []) {
			addResultMetric(container, `Processing reason · ${String(item.reason).replaceAll('_', ' ')}`, displayNumber(item.count));
		}
	}

	function renderIndicCommentTraces(container, traces) {
		if (!Array.isArray(traces) || !traces.length) return;
		const details = document.createElement('details');
		details.className = 'indic-comment-traces';
		const summary = document.createElement('summary');
		summary.textContent = `Per-comment predictions (${traces.length})`;
		details.append(summary);
		const list = document.createElement('ul');
		for (const trace of traces) {
			const item = document.createElement('li');
			const confidence = trace.probabilities
				? Math.max(trace.probabilities.positive, trace.probabilities.negative, trace.probabilities.neutral)
				: null;
			const state = trace.label || String(trace.reason || trace.status || 'unavailable').replaceAll('_', ' ');
			const language = trace.detected_language ? ` · ${trace.detected_language}` : '';
			const score = confidence == null ? '' : ` · confidence ${displayNumber(confidence * 100)}%`;
			item.textContent = `${trace.comment_id} · ${state}${language}${score}`;
			list.append(item);
		}
		details.append(list);
		container.append(details);
	}

	function formatEngagementMetric(metric) {
		if (!metric || metric.availability !== 'available' || typeof metric.value !== 'number') {
			const reason = metric?.reason ? ` (${String(metric.reason).replaceAll('_', ' ')})` : '';
			return `Unavailable${reason}`;
		}
		return metric.unit === 'percent'
			? `${metric.value.toFixed(2)}%`
			: displayNumber(metric.value);
	}

	function renderTrendSeries(list, result) {
		const series = Array.isArray(result.series) ? result.series : [];
		if (!series.length && Array.isArray(result.points) && result.points.length) {
			series.push({ metric: result.metric || 'trend metric', direction: 'not provided', points: result.points });
		}
		if (!series.length) {
			addResultMetric(list, 'Trend series', null);
			return;
		}
		for (const item of series) {
			const label = String(item.metric || 'Trend metric').replaceAll('_', ' ');
			const topicLabel = item.metric === 'topic_article_count' && item.topic_id ? ` · topic ${item.topic_id}` : '';
			addResultMetric(list, `${label}${topicLabel} direction`, String(item.direction || 'not provided').replaceAll('_', ' '));
			for (const point of item.points || []) {
				const start = formatDate(point.bucket_start);
				const end = formatDate(point.bucket_end);
				const share = String(item.metric || '').includes('share');
				const value = share ? displayNumber(point.value ?? point.normalized_value, 'share') : displayNumber(point.value ?? point.article_count);
				addResultMetric(list, `${start} to ${end} (UTC bucket; n=${displayNumber(point.sample_count)})`, value);
			}
		}
		if (result.interpretation_note) addResultMetric(list, 'Interpretation', result.interpretation_note);
	}

	function renderAnalysisCard(result) {
		const card = document.createElement('article');
		card.className = 'analysis-result-card';
		const metadata = result.metadata || {};
		const status = String(metadata.status || 'unavailable').toLowerCase();
		addResultText(card, 'h4', '', `${analysisTitle(result)} · ${metadata.subject_name || 'Subject unavailable'}`);
		const statusLabels = { success: 'Completed', partial: 'Partially completed', unavailable: 'Unavailable', failed: 'Failed', blocked: 'Restricted' };
		const statusTag = addResultText(card, 'span', 'result-status', statusLabels[status] || status.replaceAll('_', ' '));
		statusTag.dataset.status = status;
		const availabilityMessage = analysisAvailabilityMessage(result, status);
		if (availabilityMessage) addResultText(card, 'p', 'availability-message', availabilityMessage);
		const facts = document.createElement('div');
		facts.className = 'result-metadata';
		addResultText(facts, 'span', '', `Samples: ${displayNumber(metadata.sample_count)}`);
		addResultText(facts, 'span', '', `Coverage: ${String(metadata.coverage || 'unavailable').replaceAll('_', ' ')}`);
		if (metadata.content_basis) addResultText(facts, 'span', '', `Basis: ${String(metadata.content_basis).replaceAll('_', ' ')}`);
		if (metadata.method) addResultText(facts, 'span', '', `Method: ${metadata.method}`);
		if (metadata.version) addResultText(facts, 'span', '', `Version: ${metadata.version}`);
		card.append(facts);
		if (Array.isArray(metadata.limitations) && metadata.limitations.length) {
			addResultText(card, 'p', '', `Limitations: ${metadata.limitations.map(item => String(item).replaceAll('_', ' ')).join(', ')}`);
		}
		const list = document.createElement('dl');
		list.className = 'metric-list';
		const type = result.result_type;
		const moduleUnavailable = ['unavailable', 'failed', 'blocked'].includes(status);
		if (moduleUnavailable) {
			return card;
		} else if (type === 'news_rss_sentiment' || type === 'youtube_sentiment' || type === 'youtube_indic_sentiment') {
			addSentimentMetrics(list, result.distribution);
			if (type === 'youtube_sentiment' || type === 'youtube_indic_sentiment') renderCommentProcessing(list, result.processing_summary);
			if (type === 'youtube_indic_sentiment') {
				if (result.diagnostic_code) addResultMetric(list, 'Model diagnostic', String(result.diagnostic_code).replaceAll('_', ' '));
				for (const item of result.language_counts || []) addResultMetric(list, `Detected language ${item.language}`, displayNumber(item.count));
				renderIndicCommentTraces(list, result.comment_results);
			}
		} else if (type === 'news_rss_engagement_unavailable') {
			const reason = result.unavailable_reason === 'rss_feeds_do_not_provide_audience_engagement_metrics'
				? 'RSS feeds do not provide audience engagement metrics.'
				: 'Unavailable from News RSS';
			addResultMetric(list, 'Engagement', reason);
		} else if (type === 'news_rss_topic' || type === 'youtube_topic') {
			addResultMetric(list, 'Topic groups', status === 'unavailable' && !result.topics?.length
				? 'Unavailable' : displayNumber(result.topics?.length || 0));
			if (type === 'youtube_topic') addResultMetric(list, 'Unassigned eligible comments', displayNumber(result.unassigned_count));
			for (const [index, topic] of (result.topics || []).entries()) {
				const name = topic.label || `Topic label unavailable${topic.topic_id ? ` · ${topic.topic_id}` : ` · group ${index + 1}`}`;
				addResultMetric(list, `${name} · frequency`, displayNumber(topic.sample_count));
				addResultMetric(list, `${name} · share`, displayNumber(topic.sample_share, 'share'));
				if (Array.isArray(topic.comment_ids)) addResultMetric(list, `${name} · associated comments`, displayNumber(topic.comment_ids.length));
			}
			if (type === 'youtube_topic') for (const item of result.exclusions || []) {
				addResultMetric(list, `Topic excluded · ${String(item.reason).replaceAll('_', ' ')}`, displayNumber(item.count));
			}
		} else if (type === 'news_rss_aspect_sentiment' || type === 'youtube_aspect_sentiment') {
			if (status === 'unavailable') {
				addResultMetric(list, 'Aspect sentiment', 'No aspect sentiment observations are available.');
			} else {
				addResultMetric(list, 'Aspect groups', displayNumber(result.aspects?.length || 0));
				for (const [index, aspect] of (result.aspects || []).entries()) {
					addResultText(list, 'p', '', `Aspect group ${index + 1} (label not provided)`);
					addSentimentMetrics(list, aspect.distribution);
				}
			}
		} else if (type === 'youtube_engagement') {
			for (const [label, key] of [
				['Videos with views', 'videos_with_views'], ['Videos with likes', 'videos_with_likes'],
				['Videos with comments', 'videos_with_comments'], ['Videos with a like rate', 'videos_with_like_rate'],
				['Videos with a comment rate', 'videos_with_comment_rate'], ['Videos with an interaction rate', 'videos_with_interaction_rate'],
			]) addResultMetric(list, label, displayNumber(result[key]));
			for (const [label, key, format] of [
				['Mean views', 'mean_views', 'count'], ['Mean likes', 'mean_likes', 'count'],
				['Mean comments', 'mean_comments', 'count'], ['Likes per 100 views', 'mean_likes_per_100_views', 'rate'],
				['Comments per 100 views', 'mean_comments_per_100_views', 'rate'],
				['Interactions per 100 views', 'mean_interactions_per_100_views', 'rate'],
			]) addResultMetric(list, label, result[key] == null ? null : displayNumber(result[key], format));
			if (result.overall_metrics) {
				for (const [label, key] of [
					['Views', 'views'], ['Likes', 'likes'], ['Total video comments', 'total_video_comments'],
					['Total interactions', 'total_interactions'], ['Engagement rate', 'engagement_rate_percent'],
					['Collected comments for analysis', 'collected_comments'],
				]) addResultMetric(list, `Overall ${label}`, formatEngagementMetric(result.overall_metrics[key]));
			}
			for (const video of result.videos || []) {
				const identity = video.video_id || `#${video.video_ordinal}`;
				addResultText(list, 'p', '', `Video ${identity} · source statistics${video.retrieved_at ? ` · ${formatDate(video.retrieved_at)}` : ''}`);
				if (video.metrics) {
					for (const [label, key] of [
						['Views', 'views'], ['Likes', 'likes'], ['Total video comments', 'total_video_comments'],
						['Total interactions', 'total_interactions'], ['Engagement rate', 'engagement_rate_percent'],
						['Collected comments for analysis', 'collected_comments'],
					]) addResultMetric(list, `Video ${identity}: ${label}`, formatEngagementMetric(video.metrics[key]));
				} else {
					for (const [label, key, format] of [
						['Views', 'view_count', 'count'], ['Likes', 'like_count', 'count'], ['Comments', 'comment_count', 'count'],
						['Likes per 100 views', 'likes_per_100_views', 'rate'], ['Comments per 100 views', 'comments_per_100_views', 'rate'],
						['Interactions per 100 views', 'interactions_per_100_views', 'rate'],
					]) addResultMetric(list, `Video ${video.video_ordinal}: ${label}`, video[key] == null ? null : displayNumber(video[key], format));
				}
			}
		} else if (type === 'news_rss_coverage') {
			addResultMetric(list, 'Dated articles', displayNumber(result.dated_article_count));
			addResultMetric(list, 'Missing publication dates', displayNumber(result.missing_timestamp_count));
			addResultMetric(list, 'Missing publisher metadata', displayNumber(result.missing_publisher_count));
			addResultMetric(list, 'Date granularity', result.date_granularity || 'Unavailable');
			addResultMetric(list, 'Duplicate articles', displayNumber(result.duplicate_count));
			addResultMetric(list, 'Empty records', displayNumber(result.empty_count));
			addResultMetric(list, 'Irrelevant records', displayNumber(result.irrelevant_count));
			for (const bucket of result.date_buckets || []) {
				addResultMetric(list, `Publication date ${formatDate(bucket.period_start)}`, displayNumber(bucket.article_count));
			}
			for (const publisher of result.publishers || []) {
				addResultMetric(list, `Publisher: ${publisher.publisher_name}`, `${displayNumber(publisher.article_count)} articles · ${displayNumber(publisher.article_share, 'share')}`);
			}
		} else if (type === 'news_rss_trend' || type === 'youtube_trend') {
			addResultMetric(list, 'Bucket size', result.granularity ? String(result.granularity) : 'Unavailable');
			addResultMetric(list, 'Missing dates', displayNumber(result.missing_date_count ?? result.missing_timestamp_count));
			addResultMetric(list, 'Missing statistics', type === 'youtube_trend' ? displayNumber(result.missing_statistics_count) : 'Not reported');
			renderTrendSeries(list, result);
		} else {
			addResultMetric(list, 'Metrics', 'No displayable metrics were returned.');
		}
		if (list.children.length) card.append(list);
		if (type === 'youtube_sentiment' || type === 'youtube_indic_sentiment') renderSentimentCharts(card, result);
		return card;
	}

	function renderMissingModuleCard(source, analysis, outcome) {
		const card = document.createElement('article');
		card.className = 'analysis-result-card';
		addResultText(card, 'h4', '', `${analysisTitle({ analysis })} · ${source === 'youtube' ? 'YouTube' : 'News RSS'}`);
		const status = addResultText(card, 'span', 'result-status', 'Unavailable');
		status.dataset.status = 'unavailable';
		addResultText(card, 'p', 'availability-message', sourceOutcomeMessage(outcome) || 'No analysis result was returned for this source.');
		return card;
	}

	function expectedAnalyses(configuration, source) {
		const selected = configuration?.analyses;
		if (!selected) return [];
		const names = [];
		if (selected.sentiment_enabled) names.push('sentiment_analysis');
		if (selected.engagement_enabled) names.push('engagement_analysis');
		for (const analysis of selected.optional_analyses || []) {
			if (analysis !== 'multilingual_sentiment_analysis' || source === 'youtube') names.push(analysis);
		}
		return names;
	}

	function renderLegacySummary(summary) {
		const card = document.createElement('article');
		card.className = 'analysis-result-card';
		addResultText(card, 'h4', '', `${analysisTitle(summary)} · Subject ${summary.subject_index + 1}`);
		const list = document.createElement('dl');
		list.className = 'metric-list';
		addResultMetric(list, 'Samples', displayNumber(summary.sample_count));
		if (summary.positive_count != null) {
			for (const sentiment of ['positive', 'neutral', 'negative']) addResultMetric(list, `${sentiment} count`, displayNumber(summary[`${sentiment}_count`]));
		}
		card.append(list);
		return card;
	}

	function renderComparativeSummary(summary) {
		comparativeSummaryPanel.hidden = false;
		window.RealityLensResultSummary.render(summary, {
			status: comparativeSummaryStatus,
			method: comparativeSummaryMethod,
			text: comparativeSummaryText,
			detail: comparativeSummaryDetail,
		});
	}

	function renderResultData(resultData) {
		if (!resultData || typeof resultData !== 'object') throw new Error('The result response did not include result data.');
		renderSourceCoverage(resultData.source_outcomes || {}, resultData.selected_sources || []);
		sourceResults.replaceChildren();
		const analyses = Array.isArray(resultData.analysis_results) ? resultData.analysis_results : [];
		const legacySummaries = Array.isArray(resultData.analysis_summaries) ? resultData.analysis_summaries : [];
		const selectedSources = new Set(resultData.selected_sources || []);
		let missingModuleCount = 0;
		for (const [source, title] of [['youtube', 'YouTube'], ['news_rss', 'News RSS']]) {
			const group = document.createElement('section');
			group.className = 'source-result-group';
			addResultText(group, 'h3', '', title);
			const sourceItems = analyses.filter(item => item.source === source);
			const sourceSummaries = legacySummaries.filter(item => item.source === source);
			for (const item of sourceItems) group.append(renderAnalysisCard(item));
			if (!sourceItems.length) for (const item of sourceSummaries) group.append(renderLegacySummary(item));
			const availableNames = new Set([...sourceItems, ...sourceSummaries].map(item => item.analysis));
			if (selectedSources.has(source)) {
				for (const analysis of expectedAnalyses(currentJobConfiguration, source)) {
					if (!availableNames.has(analysis)) {
						missingModuleCount += 1;
						group.append(renderMissingModuleCard(source, analysis, resultData.source_outcomes?.[source]));
					}
				}
			}
			if (group.children.length === 1) {
				addResultText(group, 'p', 'empty-results', selectedSources.has(source)
					? 'No data available for this query.' : 'This source was not selected for this analysis.');
			}
			sourceResults.append(group);
		}
		renderComparativeSummary(resultData.comparative_summary);
		if (resultData.simulated === true) {
			resultsStatusTag.textContent = 'Simulated';
			resultsStateTitle.textContent = 'Simulated result';
			resultsStateMessage.textContent = resultData.message || 'No source data or analysis algorithms were used.';
		} else {
			const moduleStatuses = analyses.map(item => String(item.metadata?.status || 'unavailable').toLowerCase());
			const hasUsableResults = moduleStatuses.some(status => status === 'success' || status === 'partial') || legacySummaries.length > 0;
			const summaryFallback = resultData.comparative_summary?.generation_method === 'rule_based'
				&& resultData.comparative_summary?.status === 'fallback';
			const selectedOutcomes = [...selectedSources].map(source => resultData.source_outcomes?.[source]?.status);
			const incomplete = resultData.coverage_status !== 'complete'
				|| moduleStatuses.some(status => status !== 'success')
				|| selectedOutcomes.some(status => status && status !== 'success')
				|| missingModuleCount > 0
				|| summaryFallback
				|| !hasUsableResults;
			if (incomplete) {
				resultsStatusTag.textContent = 'Partially Completed';
				resultsStateTitle.textContent = 'Partially completed results';
				if (!hasUsableResults) resultsStateMessage.textContent = 'No data available for this query.';
				else if (summaryFallback) resultsStateMessage.textContent = 'AI Summary is currently unavailable. Other analysis results remain available.';
				else if (resultData.coverage_status === 'partial' || resultData.coverage_status === 'unavailable') {
					resultsStateMessage.textContent = resultData.coverage_note || 'Some selected analyses or sources were unavailable; available results remain visible.';
				} else {
					resultsStateMessage.textContent = 'Some selected analyses could not be completed; available results remain visible.';
				}
			} else {
				resultsStatusTag.textContent = 'Completed';
				resultsStateTitle.textContent = 'Analysis completed';
				resultsStateMessage.textContent = 'All selected analyses completed successfully.';
			}
		}
		resultComparisonNote.hidden = false;
		resultComparisonNote.dataset.status = resultData.comparison_ready === true ? 'success' : 'unavailable';
		resultComparisonNote.textContent = resultData.comparison_ready === true
			? 'Source comparison: Available. Compatibility checks passed for the assessed metrics. Source populations and counts remain separate.'
			: 'Source comparison: Unavailable. YouTube and News RSS results remain separate.';
		retryResultsButton.hidden = true;
		if (typeof analysisResultsPanel.scrollIntoView === 'function') analysisResultsPanel.scrollIntoView({ behavior: 'smooth', block: 'start' });
		return resultsStatusTag.textContent;
	}

	function clearRenderedResults() {
		resultsConfiguration.replaceChildren();
		resultsConfiguration.hidden = true;
		sourceCoverage.replaceChildren();
		sourceResults.replaceChildren();
		resultComparisonNote.hidden = true;
		delete resultComparisonNote.dataset.status;
		comparativeSummaryPanel.hidden = true;
		retryResultsButton.hidden = true;
		resultsStatusTag.textContent = 'Queued';
		resultsStateTitle.textContent = 'Waiting for status';
		resultsStateMessage.textContent = 'Job status will appear here.';
	}

	function clearJobPollTimer() {
		if (jobPollTimer !== null) clearTimeout(jobPollTimer);
		jobPollTimer = null;
	}

	function setCurrentJobId(jobId) {
		if (currentJobId !== jobId) {
			clearJobPollTimer();
			currentJobId = jobId;
			currentJobTerminal = false;
			clearRenderedResults();
			refreshJobStatusButton.disabled = false;
			if (typeof CustomEvent === 'function') {
				document.dispatchEvent(new CustomEvent('realitylens:analysis-job', { detail: { jobId } }));
			}
		}
		progressJobId.textContent = `Job ID: ${jobId}`;
	}

	function openProgressDialog() {
		if (!progressDialog.open) progressDialog.showModal();
		progressQuestion.textContent = currentJobConfiguration?.interpretation?.original_query || queryInput.value || 'Saved analysis';
		progressJobId.textContent = currentJobId ? `Job ID: ${currentJobId}` : 'Job ID unavailable';
	}

	function restoreAnalysisJob(jobId) {
		if (typeof jobId !== 'string' || !jobId) return;
		if (currentJobId === jobId) return;
		setCurrentJobId(jobId);
		analysisResultsPanel.hidden = false;
		jobStatusPanel.hidden = false;
		openProgressDialog();
		jobStatusMessage.textContent = 'Restoring this analysis and checking its current status…';
		void refreshJobStatus(false, jobId);
	}
	document.addEventListener('realitylens:restore-analysis', event => restoreAnalysisJob(event.detail?.jobId));
	// The dashboard authentication check may finish before this deferred script installs
	// its listener. Its route snapshot closes that startup ordering race without refetching.
	if (window.RealityLensRouteState?.jobId) restoreAnalysisJob(window.RealityLensRouteState.jobId);

	function scheduleJobStatusPoll(jobId) {
		clearJobPollTimer();
		if (jobId !== currentJobId) return;
		const timer = setTimeout(() => {
			if (jobPollTimer !== timer) return;
			jobPollTimer = null;
			void refreshJobStatus(true, jobId);
		}, 5000);
		jobPollTimer = timer;
	}

	async function loadCompletedResult(jobId = currentJobId) {
		resultsStateTitle.textContent = 'Loading results';
		resultsStatusTag.textContent = 'Loading';
		resultsStateMessage.textContent = 'Retrieving the saved aggregate results...';
		retryResultsButton.hidden = true;
		try {
			const envelope = await get(`analyses/${encodeURIComponent(jobId)}/result`);
			if (currentJobId !== jobId) return;
			return renderResultData(envelope.result_data);
		} catch (error) {
			if (currentJobId !== jobId) return;
			resultsStatusTag.textContent = 'Unavailable';
			resultsStateTitle.textContent = 'Results could not be loaded';
			resultsStateMessage.textContent = error.message || 'The result request failed. Try again.';
			retryResultsButton.hidden = false;
		}
	}

	async function renderJobStatus(job, jobId = currentJobId) {
		if (jobId !== currentJobId) return;
		clearJobPollTimer();
		jobStatusPanel.hidden = false;
		jobStatusValue.textContent = job.status;
		jobAttemptCount.textContent = `Attempt ${job.attempt_count}`;
		jobUpdatedAt.textContent = `Updated ${formatDate(job.completed_at || job.started_at || job.created_at)}`;
		const messages = {
			awaiting_execution: 'Analysis is in progress and awaiting worker execution. Percentage progress is not available.',
			pending: 'Analysis is in progress. Waiting for a worker to begin this analysis.',
			running: 'Analysis is in progress. Results will appear when processing is complete.',
			completed: 'Analysis processing is complete.',
			failed: job.error_summary
				? `This analysis could not be completed due to a processing error: ${job.error_summary}`
				: 'This analysis could not be completed due to a processing error.',
		};
		jobStatusMessage.textContent = messages[job.status] || `Job status: ${job.status}.`;
		progressStatus.textContent = messages[job.status] || `Job status: ${job.status}.`;
		progressQuestion.textContent = currentJobConfiguration?.interpretation?.original_query || queryInput.value || 'Saved analysis';
		progressRetry.hidden = !['failed'].includes(job.status);
		progressViewResults.hidden = job.status !== 'completed';
		analysisResultsPanel.hidden = false;
		currentJobConfiguration = job.configuration_snapshot || currentJobConfiguration;
		progressQuestion.textContent = currentJobConfiguration?.interpretation?.original_query || queryInput.value || 'Saved analysis';
		renderSavedConfiguration(currentJobConfiguration);
		currentJobTerminal = job.status === 'completed' || job.status === 'failed';
		resultsStatusTag.textContent = job.status === 'failed' ? 'Failed' : ['pending', 'running', 'awaiting_execution'].includes(job.status) ? 'Processing' : 'Completed';
		resultsStateTitle.textContent = job.status === 'failed' ? 'Analysis failed'
			: ['pending', 'running', 'awaiting_execution'].includes(job.status) ? 'Analysis processing' : 'Analysis completed';
		resultsStateMessage.textContent = messages[job.status] || `Job status: ${job.status}.`;
		if (job.status === 'completed') {
			if (progressDialog.open) progressDialog.close();
			const outcome = await loadCompletedResult(jobId);
			if (typeof CustomEvent === 'function') document.dispatchEvent(new CustomEvent('realitylens:analysis-complete', { detail: { jobId, outcome } }));
		}
		else if (job.status === 'failed') retryResultsButton.hidden = true;
		refreshJobStatusButton.disabled = false;
		if (job.status === 'pending' || job.status === 'running' || job.status === 'awaiting_execution') {
			scheduleJobStatusPoll(jobId);
		}
	}

	async function refreshJobStatus(automatic = false, requestedJobId = currentJobId) {
		const jobId = requestedJobId;
		if (!jobId || currentJobId !== jobId) return;
		if (!automatic) refreshJobStatusButton.disabled = true;
		if (jobStatusRequest?.jobId === jobId) return jobStatusRequest.promise;

		const requestState = { jobId, promise: null };
		requestState.promise = (async () => {
			try {
				const job = await get(`analyses/${encodeURIComponent(jobId)}`);
				if (currentJobId !== jobId) return;
				if (!job || typeof job.status !== 'string' || typeof job.attempt_count !== 'number') throw new Error('The job status response was incomplete.');
				await renderJobStatus(job, jobId);
			} catch (error) {
				if (currentJobId !== jobId) return;
				jobStatusMessage.textContent = error.message || 'Job status could not be refreshed.';
				analysisResultsPanel.hidden = false;
				resultsStatusTag.textContent = 'Status error';
				resultsStateTitle.textContent = 'Job status could not be loaded';
				resultsStateMessage.textContent = error.message || 'Job status could not be refreshed.';
				retryResultsButton.hidden = false;
				progressStatus.textContent = error.message || 'Job status could not be refreshed.';
				progressRetry.hidden = false;
			} finally {
				if (jobStatusRequest === requestState) jobStatusRequest = null;
				if (currentJobId === jobId) refreshJobStatusButton.disabled = false;
			}
		})();
		jobStatusRequest = requestState;
		return requestState.promise;
	}

	function resetNewAnalysisWorkspace() {
		if ((currentJobId && !currentJobTerminal) || (currentDraft && !currentJobId)) return;
		clearJobPollTimer();
		jobStatusRequest = null;
		currentJobId = null;
		currentJobTerminal = false;
		currentJobConfiguration = null;
		currentDraft = null;
		draftDirty = false;
		draftSaving = false;
		draftStarting = false;
		conflictNeedsReload = false;
		startAttempted = false;
		confirmationInFlight = false;
		draftCreationPending = false;
		interpretation = null;
		confirmedInterpretation = null;
		pendingUnderstandingQuery = null;
		understandingRequestId += 1;
		queryForm.reset?.();
		editor.hidden = true;
		draftPanel.hidden = true;
		jobStatusPanel.hidden = true;
		analysisResultsPanel.hidden = true;
		clearRenderedResults();
		if (dialog.open) dialog.close();
		if (progressDialog.open) progressDialog.close();
		understandButton.disabled = false;
		understandButton.innerHTML = 'Understand &amp; Review <span aria-hidden="true">&#8594;</span>';
		confirmButton.disabled = false;
		confirmButton.textContent = 'Start Analysis';
		retryResultsButton.hidden = true;
		refreshJobStatusButton.disabled = false;
		for (const input of document.querySelectorAll('input[name="source"], input[name="analysis"], #wikipediaContext')) {
			input.checked = input.defaultChecked;
		}
		updateSelectionSummary();
		clearFeedback();
	}

	async function startDraft() {
		if (!currentDraft || draftDirty || draftStarting || conflictNeedsReload) return;
		draftStarting = true;
		startAnalysisButton.disabled = true;
		draftStatusMessage.textContent = 'Starting the saved analysis draft…';
		try {
			const started = await post(`analysis-drafts/${encodeURIComponent(currentDraft.id)}/start`, { expected_revision: currentDraft.revision });
			if (typeof started.job_id !== 'string' || started.status !== 'pending') throw new Error('The start response did not match the analysis-draft contract.');
			setCurrentJobId(started.job_id);
			currentJobConfiguration = currentDraft.configuration;
			analysisResultsPanel.hidden = false;
			progressQuestion.textContent = confirmedInterpretation?.original_query || queryInput.value;
			if (dialog.open) dialog.close();
			progressDialog.showModal();
			for (const input of document.querySelectorAll('input[name="source"], input[name="analysis"], #wikipediaContext')) input.disabled = true;
			syncDraftPanel('The draft was started. Checking job status…');
			jobStatusPanel.hidden = false;
			jobStatusValue.textContent = started.status;
			jobStatusMessage.textContent = 'Awaiting worker execution. Checking the current job status…';
			await refreshJobStatus();
		} catch (error) {
			if (error.code === 'analysis_draft_revision_conflict' || error.code === 'analysis_draft_expired' || error.code === 'analysis_draft_consumed') {
				conflictNeedsReload = true;
				draftStatusLabel.textContent = error.code === 'analysis_draft_expired' ? 'Draft expired' : error.code === 'analysis_draft_consumed' ? 'Draft already started' : 'Revision conflict';
				draftStatusMessage.textContent = `${error.message} Reload the draft before retrying.`;
			} else {
				draftStatusMessage.textContent = error.message || 'The analysis draft could not be started.';
			}
			confirmationStatus.textContent = draftStatusMessage.textContent;
		} finally {
			draftStarting = false;
			syncDraftPanel();
		}
	}

	async function runUnderstanding(event) {
		event?.preventDefault();
		clearFeedback();
		if (currentDraft || currentJobId) {
				showFeedback('This analysis already has a saved draft. Reload the workspace before starting a different question.', 'warning');
			return;
		}
		if (!queryForm.reportValidity()) return;
		const query = queryInput.value.trim();
		if (!query) { showFeedback('Enter a research question before continuing.', 'error'); return; }
		const requestId = ++understandingRequestId;
		pendingUnderstandingQuery = query;
		interpretation = null;
		confirmedInterpretation = null;
		editor.hidden = true;
		draftPanel.hidden = true;
		understandButton.disabled = true;
		understandButton.textContent = 'Understanding…';
		showFeedback('Understanding the question…');
		try {
			const data = await post('query-understanding', { query });
			if (requestId !== understandingRequestId || queryInput.value.trim() !== query) return;
			if (!analysisFlow.isCurrentInterpretation(data, query)) {
				throw new Error(`Query understanding is stale or unsupported. Expected version ${analysisFlow.CURRENT_INTERPRETATION_VERSION}; run it again after the backend update.`);
			}
			renderInterpretation(data);
			populateConfirmation(collectInterpretation());
			const initialValidation = validateChoices(collectInterpretation());
			confirmationStatus.textContent = initialValidation
				? `Complete these choices before confirming: ${initialValidation}`
				: 'Review and edit the interpretation and selections before starting.';
			confirmButton.hidden = false;
			confirmButton.disabled = Boolean(initialValidation);
			confirmButton.textContent = 'Start Analysis';
			cancelConfirmation.textContent = 'Cancel';
			lastReviewTrigger = understandButton;
			dialog.showModal();
		} catch (error) {
			if (requestId === understandingRequestId) {
				interpretation = null;
				confirmedInterpretation = null;
				editor.hidden = true;
				showFeedback(error.message || 'The question could not be understood. Please try again.', 'error');
			}
		} finally {
			if (requestId === understandingRequestId) {
				pendingUnderstandingQuery = null;
				understandButton.disabled = false;
				understandButton.innerHTML = 'Understand &amp; Review <span aria-hidden="true">&#8594;</span>';
			}
		}
	}

	async function confirmInterpretation() {
		if (confirmationInFlight || startAttempted) return;
		if (!analysisFlow.isCurrentInterpretation(interpretation, queryInput.value)) {
			dialog.close();
			showFeedback('Refreshing query understanding. Review the current subject before confirming.', 'warning');
			await runUnderstanding({ preventDefault() {} });
			return;
		}
		const payload = collectInterpretation();
		const validationMessage = validateChoices(payload);
		if (validationMessage) { confirmationStatus.textContent = validationMessage; return; }
		if (currentDraft && draftDirty) {
			confirmationStatus.textContent = 'Save the edited draft before starting it.';
			return;
		}
		confirmationInFlight = true;
		confirmButton.disabled = true;
		confirmButton.textContent = confirmedInterpretation ? (currentDraft ? 'Starting analysis…' : 'Saving draft…') : 'Starting analysis…';
		confirmationStatus.textContent = currentDraft ? 'Starting the saved draft…' : confirmedInterpretation ? 'Saving the complete selected configuration as a draft…' : 'Confirming the configuration and preparing the analysis…';
		try {
			if (!confirmedInterpretation) {
				const data = await post('query-understanding/confirm', payload);
				if (!data.confirmed_interpretation || data.collection_started !== false) {
					throw new Error('The confirmation response did not match the no-collection contract.');
				}
				confirmedInterpretation = data.confirmed_interpretation;
			}
			interpretation = confirmedInterpretation;
			if (!currentDraft) {
				draftCreationPending = true;
				await createDraft();
				draftCreationPending = false;
			}
			startAttempted = true;
			await startDraft();
			if (currentJobId) {
				dialog.close();
				showFeedback('Analysis started. You can minimize progress while status checks continue.', 'success');
			} else {
				startAttempted = false;
				confirmButton.hidden = false;
				confirmButton.disabled = conflictNeedsReload || draftDirty;
				confirmButton.textContent = 'Retry Start Analysis';
			}
		} catch (error) {
			draftCreationPending = false;
			confirmationStatus.textContent = error.message || 'The interpretation or draft could not be saved.';
			confirmButton.disabled = false;
			confirmButton.textContent = currentDraft ? 'Retry Start Analysis' : confirmedInterpretation ? 'Retry draft save' : 'Start Analysis';
		} finally {
			confirmationInFlight = false;
			if (!currentJobId && !draftCreationPending) confirmButton.disabled = conflictNeedsReload || draftDirty;
		}
	}

	document.addEventListener('realitylens:new-analysis', resetNewAnalysisWorkspace);
	queryForm.addEventListener('submit', runUnderstanding);
	document.getElementById('addSubject').addEventListener('click', () => appendSubject());
	confirmButton.addEventListener('click', confirmInterpretation);
	reloadDraftButton.addEventListener('click', loadLatestDraft);
	saveDraftButton.addEventListener('click', saveDraftChanges);
	startAnalysisButton.addEventListener('click', startDraft);
	refreshJobStatusButton.addEventListener('click', () => refreshJobStatus());
	retryResultsButton.addEventListener('click', () => refreshJobStatus());
	backToAnalysisButton.addEventListener('click', () => {
		analysisResultsPanel.hidden = true;
		understandButton.focus();
	});
	document.getElementById('closeConfirmation').addEventListener('click', () => dialog.close());
	document.getElementById('cancelConfirmation').addEventListener('click', () => dialog.close());
	for (const input of document.querySelectorAll('input[name="source"], input[name="analysis"], #wikipediaContext')) {
		input.addEventListener('change', () => { updateSelectionSummary(); updateConfirmationReadiness(); });
	}
	document.getElementById('closeProgress').addEventListener('click', () => progressDialog.close());
	progressRetry.addEventListener('click', () => refreshJobStatus());
	progressViewResults.addEventListener('click', () => {
		progressDialog.close();
		analysisResultsPanel.hidden = false;
		analysisResultsPanel.scrollIntoView({ behavior: 'smooth', block: 'start' });
	});
	dialog.addEventListener('close', () => {
		if (lastReviewTrigger) lastReviewTrigger.focus();
		lastReviewTrigger = null;
	});
	function handleEditorChange(event) {
		clearFeedback();
		const target = event.target;
		if (currentDraft && target.matches('input[name="source"], input[name="analysis"], #wikipediaContext')) {
			setDraftDirty(true);
		} else if (!currentDraft && target.matches('#interpretationIntent, #interpretationContext, #interpretationTime, #interpretationAspects, .subject-card input, .subject-card textarea, .subject-card select')) {
			confirmedInterpretation = null;
		}
		updateConfirmationReadiness();
	}
	editor.addEventListener('input', handleEditorChange);
	editor.addEventListener('change', handleEditorChange);
	queryInput.addEventListener('input', () => {
		clearFeedback();
		const currentQuery = queryInput.value.trim();
		const activeQuery = interpretation?.original_query ?? pendingUnderstandingQuery;
		if (activeQuery !== undefined && activeQuery !== null && currentQuery !== activeQuery) {
			if (dialog.open) dialog.close();
			understandingRequestId += 1;
			pendingUnderstandingQuery = null;
			interpretation = null;
			confirmedInterpretation = null;
			editor.hidden = true;
			understandButton.disabled = false;
			understandButton.innerHTML = 'Understand &amp; Review <span aria-hidden="true">&#8594;</span>';
			if (!currentDraft) showFeedback('The question changed. Understand it again before reviewing or confirming.', 'warning');
		}
	});
	document.getElementById('sourceContractNote').textContent = 'The current comparison configuration requires both YouTube and News RSS. You can change them here, but both must be selected to confirm.';
})();

