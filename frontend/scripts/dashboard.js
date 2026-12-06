(() => {
	'use strict';

	const API_BASE = (window.REALITYLENS_API_BASE || '').replace(/\/+$/, '');
	const authSession = window.RealityLensAuthSession;
	const TOKEN_KEY = authSession?.TOKEN_KEY || 'realitylens_access_token';
	const layout = document.getElementById('layout');
	const authGuard = document.getElementById('authGuard');
	const logoExpand = document.getElementById('logoExpand');
	const collapseToggle = document.getElementById('toggle');
	const mobileToggle = document.getElementById('mobileToggle');
	const mobileViewport = matchMedia('(max-width:650px)');
	const profileToggle = document.getElementById('profileToggle');
	const profileMenu = document.getElementById('profileMenu');
	const logoutButton = document.getElementById('logoutButton');
	const logoutError = document.getElementById('logoutError');
	const navItems = [...document.querySelectorAll('.nav a[data-view]')];
	const recentToggle = document.getElementById('recentToggle');
	const recentPanel = document.getElementById('recentPanel');
	const recentSearch = document.getElementById('recentSearch');
	const recentList = document.getElementById('recentList');
	const recentLoadMore = document.getElementById('recentLoadMore');
	const recentViewAll = document.getElementById('recentViewAll');
	const homeView = document.getElementById('home');
	const newAnalysisView = document.getElementById('new-analysis');
	const historyView = document.getElementById('history');
	const settingsView = document.getElementById('settings');
	const historyStatus = document.getElementById('historyStatus');
	const historyList = document.getElementById('historyList');
	const historyLoadMore = document.getElementById('historyLoadMore');
	const settingsStatus = document.getElementById('settingsStatus');
	const settingsContent = document.getElementById('settingsContent');
	const settingsSaveButton = document.getElementById('settingsSaveButton');
	const viewTitle = document.getElementById('viewTitle');
	const greeting = document.getElementById('greeting');
	const today = document.getElementById('today');
	const homeNewAnalysis = document.getElementById('homeNewAnalysis');
	const homeQuestionForm = document.getElementById('homeQuestionForm');
	const homeQuestionInput = document.getElementById('homeQuestionInput');
	const homeRecentAnalyses = document.getElementById('homeRecentAnalyses');
	let profileMenuOpen = false;
	let lastDrawerTrigger = null;
	let currentView = 'home';
	let recentItems = [];
	let recentOffset = 0;
	let recentLoaded = false;
	let recentLoading = false;
	const recentOutcomes = new Map();

	function redirectToAuthentication() {
		const token = sessionStorage.getItem(TOKEN_KEY);
		if (token && authSession) {
			authSession.handleInvalidSession({ status: 401 }, { error: { code: 'not_authenticated' } }, token);
			return;
		}
		sessionStorage.removeItem(TOKEN_KEY);
		window.location.replace('auth.html');
	}

	function showGuardError() {
		authGuard.innerHTML = '<div class="guard-error"><strong>Your session could not be verified.</strong><span>Reconnect to RealityLens and try again.</span><button type="button" id="guardReturn">Return to sign in</button></div>';
		document.getElementById('guardReturn').addEventListener('click', redirectToAuthentication);
	}

	async function loadCurrentUser(token) {
		let response;
		try {
			const url = `${API_BASE}/api/v1/users/me`;
			response = authSession?.fetchAuthenticated
				? await authSession.fetchAuthenticated(url, { method: 'GET', headers: { 'Accept': 'application/json' } })
				: await fetch(url, { method: 'GET', credentials: 'include', headers: { 'Accept': 'application/json', 'Authorization': `Bearer ${token}` } });
		} catch (_error) {
			showGuardError();
			return false;
		}
		let payload;
		try { payload = await response.json(); }
		catch (_error) {
			showGuardError();
			return false;
		}
		if (!response.ok) {
			showGuardError();
			return false;
		}
		const user = payload?.data;
		if (!user || typeof user.name !== 'string' || typeof user.email !== 'string' || user.is_verified !== true) {
			showGuardError();
			return false;
		}
		setProfile(user);
		return true;
	}

	function setProfile(user) {
		for (const name of document.querySelectorAll('[data-profile-name]')) name.textContent = user.name;
		for (const email of document.querySelectorAll('[data-profile-email]')) email.textContent = user.email;
		const initials = user.name.trim().split(/\s+/).slice(0, 2).map(part => part[0]).join('').toUpperCase();
		document.getElementById('profileAvatar').textContent = initials || 'RL';
		const now = new Date();
		const hour = now.getHours();
		const salutation = hour < 12 ? 'Good morning' : hour < 18 ? 'Good afternoon' : 'Good evening';
		greeting.textContent = `${salutation}, ${user.name}`;
		today.dateTime = `${now.getFullYear()}-${String(now.getMonth() + 1).padStart(2, '0')}-${String(now.getDate()).padStart(2, '0')}`;
		today.textContent = new Intl.DateTimeFormat(undefined, { month: 'long', day: 'numeric', year: 'numeric' }).format(now);
	}

	function updateSidebarControls() {
		const mobile = mobileViewport.matches;
		const collapsed = layout.classList.contains('collapsed');
		const mobileOpen = layout.classList.contains('mobile-open');
		logoExpand.disabled = mobile || !collapsed;
		logoExpand.setAttribute('aria-expanded', String(!mobile && !collapsed));
		logoExpand.setAttribute('aria-label', mobile ? 'RealityLens' : collapsed ? 'Expand sidebar' : 'Sidebar expanded');
		collapseToggle.setAttribute('aria-expanded', String(mobile ? mobileOpen : !collapsed));
		collapseToggle.setAttribute('aria-label', mobile ? 'Close navigation' : 'Collapse sidebar');
		mobileToggle.setAttribute('aria-expanded', String(mobileOpen));
		mobileToggle.setAttribute('aria-label', mobileOpen ? 'Close navigation' : 'Open navigation');
	}

	function setActiveNav(item) {
		for (const navItem of navItems) {
			navItem.classList.toggle('active', navItem === item);
			if (navItem === item) navItem.setAttribute('aria-current', 'page');
			else navItem.removeAttribute('aria-current');
		}
	}

	function closeProfileMenu() {
		profileMenuOpen = false;
		profileMenu.hidden = true;
		profileToggle.setAttribute('aria-expanded', 'false');
	}

	function closeDrawer(restoreFocus = true) {
		closeProfileMenu();
	}


	async function workspaceRequest(path, method = 'GET', body = undefined) {
		const token = authSession?.getAccessToken() || sessionStorage.getItem(TOKEN_KEY);
		const headers = { 'Accept': 'application/json' };
		const options = { method, credentials: 'include', headers };
		if (body !== undefined) { headers['Content-Type'] = 'application/json'; options.body = JSON.stringify(body); }
		let response;
		try {
			response = authSession?.fetchAuthenticated
				? await authSession.fetchAuthenticated(`${API_BASE}/api/v1/${path}`, options)
				: await fetch(`${API_BASE}/api/v1/${path}`, { ...options, headers: { ...headers, 'Authorization': `Bearer ${token}` } });
		} catch (_error) { throw new Error('RealityLens could not reach the server. Check your connection and try again.'); }
		let payload;
		try { payload = await response.json(); } catch (_error) { throw new Error('RealityLens returned an unreadable response.'); }
		if (!response.ok) throw new Error(payload?.error?.message || 'The request could not be completed.');
		return payload?.data;
	}

	function formatJobDate(value) {
		if (!value) return 'Date unavailable';
		const date = new Date(value);
		return Number.isNaN(date.valueOf()) ? 'Date unavailable' : new Intl.DateTimeFormat(undefined, { dateStyle: 'medium', timeStyle: 'short' }).format(date);
	}

	function jobStatusLabel(job) {
		if (job.presentationStatus) return job.presentationStatus;
		if (recentOutcomes.has(job.id)) return recentOutcomes.get(job.id);
		switch (job.status) {
			case 'completed': return 'Completed';
			case 'failed': return 'Failed';
			case 'pending':
			case 'running':
			case 'awaiting_execution': return 'Processing';
			default: return String(job.status || 'unknown').replaceAll('_', ' ');
		}
	}

	function jobTitle(job) {
		return job.configuration_snapshot?.interpretation?.subjects?.map(subject => subject.name).filter(Boolean).join(' · ')
			|| job.confirmed_query || job.query
			|| 'Untitled analysis';
	}

	function renderJobList(container, jobs, compact = false) {
		container.replaceChildren();
		if (!jobs.length) {
			const empty = document.createElement('p'); empty.className = 'empty-results';
			empty.textContent = 'No analyses yet. Start with a research question to see activity here.';
			container.append(empty); return;
		}
		for (const job of jobs) {
			const row = document.createElement('article'); row.className = 'history-item';
			const details = document.createElement('div');
			const title = document.createElement('h3');
			title.textContent = jobTitle(job);
			const meta = document.createElement('p'); meta.textContent = `${jobStatusLabel(job)} · ${formatJobDate(job.created_at)}`;
			details.append(title, meta);
			const action = document.createElement('button'); action.type = 'button'; action.className = 'secondary-button'; action.textContent = compact ? 'Open' : 'View analysis';
			action.addEventListener('click', () => {
				document.dispatchEvent(new CustomEvent('realitylens:open-analysis', { detail: { jobId: job.id } }));
				closeDrawer(false);
			});
			row.append(details, action); container.append(row);
		}
	}

	function renderRecentList() {
		recentList.replaceChildren();
		const query = recentSearch.value.trim().toLocaleLowerCase();
		const matchingItems = recentItems.filter(job => `${jobTitle(job)} ${jobStatusLabel(job)}`.toLocaleLowerCase().includes(query));
		if (!matchingItems.length) {
			const message = document.createElement('p');
			message.className = 'recent-message';
			message.textContent = query ? 'No loaded analyses match this search.' : 'No analyses yet. Start with a research question.';
			recentList.append(message);
			return;
		}
		for (const job of matchingItems) {
			const button = document.createElement('button');
			button.type = 'button';
			button.className = 'recent-analysis';
			button.setAttribute('aria-label', `Open ${jobTitle(job)} · ${jobStatusLabel(job)}`);
			const title = document.createElement('span');
			title.className = 'recent-analysis-title';
			title.textContent = jobTitle(job);
			const status = document.createElement('span');
			status.className = 'recent-analysis-status';
			status.dataset.status = String(jobStatusLabel(job)).toLowerCase().replaceAll(' ', '-');
			status.textContent = jobStatusLabel(job);
			button.append(title, status);
			button.addEventListener('click', () => {
				document.dispatchEvent(new CustomEvent('realitylens:open-analysis', { detail: { jobId: job.id } }));
				closeDrawer(false);
			});
			recentList.append(button);
		}
	}

	async function loadRecentAnalyses(reset = false) {
		if (recentLoading) return;
		if (reset) {
			recentItems = [];
			recentOffset = 0;
			recentLoaded = false;
			recentList.replaceChildren();
		}
		recentLoading = true;
		recentLoadMore.disabled = true;
		if (!recentItems.length) {
			const message = document.createElement('p');
			message.className = 'recent-message';
			message.textContent = 'Loading saved analyses…';
			recentList.replaceChildren(message);
		}
		try {
			const history = await workspaceRequest(`analyses?limit=50&offset=${recentOffset}`);
			const items = Array.isArray(history?.items) ? history.items : [];
			recentItems.push(...items);
			recentOffset += items.length;
			recentLoaded = true;
			recentLoadMore.hidden = items.length < 50;
			renderRecentList();
		} catch (error) {
			const message = document.createElement('p');
			message.className = 'recent-message';
			message.textContent = error.message || 'Recent analyses could not be loaded. Try again.';
			recentList.replaceChildren(message);
			recentLoadMore.hidden = true;
			recentLoaded = false;
		} finally {
			recentLoading = false;
			recentLoadMore.disabled = false;
		}
	}

	async function loadHomeRecent() {
		if (!homeRecentAnalyses) return;
		try {
			const history = await workspaceRequest('analyses?limit=5&offset=0');
			renderJobList(homeRecentAnalyses, Array.isArray(history?.items) ? history.items : [], true);
		} catch (_error) {
			const message = document.createElement('p'); message.className = 'empty-results';
			message.textContent = 'Recent analyses could not be loaded. Open History to retry.';
			homeRecentAnalyses.replaceChildren(message);
		}
	}

	async function renderHistory() {
		historyList.replaceChildren();
		historyStatus.textContent = 'Loading your analyses…';
		let offset = 0;
		const loadPage = async () => {
			historyLoadMore.disabled = true;
			historyStatus.textContent = offset ? 'Loading more analyses…' : 'Loading your analyses…';
			try {
				const history = await workspaceRequest(`analyses?limit=50&offset=${offset}`);
				const items = Array.isArray(history?.items) ? history.items : [];
				const page = document.createElement('div'); renderJobList(page, items);
				if (items.length) for (const item of page.children) historyList.append(item);
				else if (!offset) historyList.append(...page.children);
				offset += items.length;
				historyLoadMore.hidden = items.length < 50;
				historyStatus.textContent = offset ? 'Select a saved analysis to open its current status and results.' : '';
			} catch (error) { historyStatus.textContent = error.message; }
			finally { historyLoadMore.disabled = false; }
		};
		historyLoadMore.onclick = loadPage;
		await loadPage();
	}

	async function renderSettings() {
		settingsContent.replaceChildren();
		settingsStatus.textContent = 'Loading saved preferences…';
		settingsSaveButton.disabled = true;
		try {
			const response = await workspaceRequest('users/me/settings');
			const preferences = response?.preferences;
			if (!preferences?.youtube_sampling || !preferences?.analysis) throw new Error('Saved preferences were not available.');
			const form = document.createElement('form'); form.id = 'settingsForm'; form.className = 'settings-form';
			const title = document.createElement('h3'); title.textContent = 'YouTube sampling limits'; form.append(title);
			const fields = [['max_relevant_videos', 'Maximum videos per subject'], ['comments_per_video', 'Comments per video'], ['max_target_comments', 'Maximum comments per subject']];
			for (const [name, labelText] of fields) {
				const label = document.createElement('label'); label.textContent = labelText;
				const input = document.createElement('input'); input.type = 'number'; input.min = '1'; input.step = '1'; input.name = name; input.value = String(preferences.youtube_sampling[name]);
				label.append(input); form.append(label);
			}
			const fieldset = document.createElement('fieldset'); const legend = document.createElement('legend'); legend.textContent = 'Default analysis preferences'; fieldset.append(legend);
			const supported = [['sentiment_enabled', 'Sentiment'], ['engagement_enabled', 'Engagement'], ['topic_identification', 'Topic analysis'], ['aspect_based_sentiment', 'Aspect-based sentiment'], ['trend_analysis', 'Trend analysis']];
			for (const [name, labelText] of supported) {
				const label = document.createElement('label'); label.className = 'settings-choice'; const input = document.createElement('input'); input.type = 'checkbox'; input.name = name;
				input.checked = name.endsWith('_enabled') ? Boolean(preferences.analysis[name]) : Boolean(preferences.analysis.optional_techniques?.[name]);
				label.append(input, document.createTextNode(labelText)); fieldset.append(label);
			}
			form.append(fieldset);
			const feedback = document.createElement('p'); feedback.className = 'workspace-view-status'; feedback.setAttribute('role', 'status'); form.append(feedback);
			form.addEventListener('submit', async event => {
				event.preventDefault();
				if (settingsSaveButton.disabled) return;
				settingsSaveButton.disabled = true;
				settingsSaveButton.textContent = 'Saving…';
				feedback.textContent = 'Saving preferences…';
				const optional = {}; for (const [name] of supported.slice(2)) optional[name] = form.elements.namedItem(name).checked;
				const body = { youtube_sampling: Object.fromEntries(fields.map(([name]) => [name, Number(form.elements.namedItem(name).value)])), analysis: {
					sentiment_enabled: form.elements.namedItem('sentiment_enabled').checked,
					engagement_enabled: form.elements.namedItem('engagement_enabled').checked,
					optional_techniques: { ...preferences.analysis.optional_techniques, ...optional },
				} };
				try { await workspaceRequest('users/me/settings', 'PUT', body); feedback.textContent = 'Preferences saved.'; }
				catch (error) { feedback.textContent = error.message; }
				finally {
					settingsSaveButton.disabled = false;
					settingsSaveButton.textContent = 'Save Changes';
				}
			});
			settingsStatus.textContent = 'These preferences are saved to your account. A job uses the sampling limits saved in its confirmed draft.';
			settingsContent.append(form);
			settingsSaveButton.disabled = false;
		} catch (error) { settingsStatus.textContent = error.message; }
	}

	function syncRoute(view = currentView, jobId = new URL(window.location.href).searchParams.get('job_id')) {
		const url = new URL(window.location.href);
		url.searchParams.set('view', view);
		if (jobId) url.searchParams.set('job_id', jobId);
		else url.searchParams.delete('job_id');
		window.history.replaceState({}, '', url);
		window.RealityLensRouteState = { view, jobId: jobId || null };
	}

	function showView(view, trigger, updateRoute = true) {
		const isAnalysis = view === 'new-analysis';
		const isHistory = view === 'history';
		const isSettings = view === 'settings';
		currentView = isAnalysis ? 'new-analysis' : isHistory ? 'history' : isSettings ? 'settings' : 'home';
		closeDrawer(false);
		homeView.hidden = currentView !== 'home';
		newAnalysisView.hidden = !isAnalysis;
		historyView.hidden = !isHistory;
		settingsView.hidden = !isSettings;
		viewTitle.textContent = currentView === 'new-analysis' ? 'New Analysis'
			: currentView === 'history' ? 'History'
			: currentView === 'settings' ? 'Settings' : 'Home';
		setActiveNav(trigger);
		closeProfileMenu();
		if (mobileViewport.matches) layout.classList.remove('mobile-open');
		updateSidebarControls();
		if (updateRoute) syncRoute(currentView, isAnalysis ? null : undefined);
		if (currentView === 'home') void loadHomeRecent();
		if (isHistory) void renderHistory();
		if (isSettings) void renderSettings();
	}

	function bindWorkspaceEvents() {
		logoExpand.addEventListener('click', () => {
			layout.classList.remove('collapsed');
			updateSidebarControls();
		});
		collapseToggle.addEventListener('click', () => {
			if (mobileViewport.matches) layout.classList.remove('mobile-open');
			else layout.classList.add('collapsed');
			updateSidebarControls();
		});
		mobileToggle.addEventListener('click', () => {
			layout.classList.toggle('mobile-open');
			updateSidebarControls();
		});
		for (const item of navItems) {
			item.addEventListener('click', event => {
				event.preventDefault();
				if (item.dataset.view === 'new-analysis') document.dispatchEvent(new CustomEvent('realitylens:new-analysis'));
				showView(item.dataset.view, item);
			});
		}

		homeNewAnalysis?.addEventListener('click', () => {
			document.dispatchEvent(new CustomEvent('realitylens:new-analysis'));
			showView('new-analysis', navItems.find(item => item.dataset.view === 'new-analysis'));
		});
		homeQuestionForm?.addEventListener('submit', event => {
			event.preventDefault(); const query = homeQuestionInput.value.trim(); if (!query) return;
			document.dispatchEvent(new CustomEvent('realitylens:new-analysis'));
			showView('new-analysis', navItems.find(item => item.dataset.view === 'new-analysis'));
			document.getElementById('queryInput').value = query;
			document.getElementById('queryForm').requestSubmit();
		});
		document.getElementById('homeViewHistory')?.addEventListener('click', () => showView('history', navItems.find(item => item.dataset.view === 'history')));
		recentToggle.addEventListener('click', () => {
			if (layout.classList.contains('collapsed')) layout.classList.remove('collapsed');
			const expanded = recentToggle.getAttribute('aria-expanded') !== 'true';
			recentToggle.setAttribute('aria-expanded', String(expanded));
			recentPanel.hidden = !expanded;
			if (expanded && !recentLoaded) void loadRecentAnalyses();
			updateSidebarControls();
		});
		recentSearch.addEventListener('input', renderRecentList);
		recentLoadMore.addEventListener('click', () => void loadRecentAnalyses());
		recentViewAll.addEventListener('click', () => showView('history', null));
		document.addEventListener('realitylens:open-analysis', event => {
			const jobId = event.detail?.jobId; if (typeof jobId !== 'string' || !jobId) return;
			showView('new-analysis', navItems.find(item => item.dataset.view === 'new-analysis'));
			document.dispatchEvent(new CustomEvent('realitylens:restore-analysis', { detail: { jobId } }));
		});
		document.addEventListener('realitylens:analysis-complete', event => {
			const { jobId, outcome } = event.detail || {};
			if (jobId && outcome) {
				recentOutcomes.set(jobId, outcome);
				if (recentItems.some(item => item.id === jobId)) renderRecentList();
			}
			showView('new-analysis', navItems.find(item => item.dataset.view === 'new-analysis'));
			if (jobId) syncRoute('new-analysis', jobId);
			void loadHomeRecent();
			if (recentLoaded) void loadRecentAnalyses(true);
		});

		document.addEventListener('realitylens:analysis-job', event => {
			const jobId = event.detail?.jobId;
			if (typeof jobId === 'string' && jobId) {
				window.RealityLensRouteState = { view: currentView, jobId };
				syncRoute(currentView, jobId);
			}
		});
		profileToggle.addEventListener('click', () => {
			profileMenuOpen = !profileMenuOpen;
			profileMenu.hidden = !profileMenuOpen;
			profileToggle.setAttribute('aria-expanded', String(profileMenuOpen));
		});
		logoutButton.addEventListener('click', logout);
		document.addEventListener('click', event => {
			if (profileMenuOpen && !event.target.closest('#profileMenu') && !event.target.closest('#profileToggle')) closeProfileMenu();
			if (mobileViewport.matches && layout.classList.contains('mobile-open') && !event.target.closest('.sidebar') && !event.target.closest('#mobileToggle')) {
				layout.classList.remove('mobile-open');
				updateSidebarControls();
			}
		});
		document.addEventListener('keydown', event => {
			if (event.key === 'Escape') {
				if (profileMenuOpen) { closeProfileMenu(); profileToggle.focus(); }
			}
		});
		window.addEventListener('resize', () => {
			if (!mobileViewport.matches) layout.classList.remove('mobile-open');
			updateSidebarControls();
		});
		updateSidebarControls();
	}

	async function logout() {
		const token = sessionStorage.getItem(TOKEN_KEY);
		logoutButton.disabled = true;
		if (logoutError) {
			logoutError.hidden = true;
			logoutError.textContent = '';
		}
		try {
			const url = `${API_BASE}/api/v1/auth/logout`;
			const response = authSession?.fetchAuthenticated
				? await authSession.fetchAuthenticated(url, { method: 'POST', headers: { 'Accept': 'application/json' } })
				: await fetch(url, { method: 'POST', credentials: 'include', headers: { 'Accept': 'application/json', 'Authorization': `Bearer ${token}` } });
			if (!response.ok) throw new Error('Logout could not be completed. Please try again.');
		} catch (_error) {
			logoutButton.disabled = false;
			logoutButton.removeAttribute?.('title');
			if (logoutError) {
				logoutError.textContent = 'Logout could not reach RealityLens. Check your connection and retry.';
				logoutError.hidden = false;
			}
			return;
		}
		if (authSession?.clearAccessToken) authSession.clearAccessToken();
		else sessionStorage.removeItem(TOKEN_KEY);
		window.location.replace('/');
	}

	async function initialize() {
		const token = authSession?.getAccessToken() || sessionStorage.getItem(TOKEN_KEY);
		if (!token && !authSession?.fetchAuthenticated) {
			window.location.replace('auth.html');
			return;
		}
		if (!(await loadCurrentUser(token))) return;
		authGuard.hidden = true;
		layout.hidden = false;
		bindWorkspaceEvents();
		let lastSessionCheckAt = Date.now();
		const validateOnReturn = () => {
			if (document.visibilityState === 'hidden' || Date.now() - lastSessionCheckAt < 5000) return;
			lastSessionCheckAt = Date.now();
			void loadCurrentUser(authSession?.getAccessToken() || sessionStorage.getItem(TOKEN_KEY));
		};
		window.addEventListener('focus', validateOnReturn);
		document.addEventListener('visibilitychange', validateOnReturn);
		const url = new URL(window.location.href);
		const requestedView = url.searchParams.get('view');
		const restoredView = ['new-analysis', 'history', 'settings'].includes(requestedView) ? requestedView : 'home';
		const restoredJobId = url.searchParams.get('job_id');
		showView(restoredView, navItems.find(item => item.dataset.view === restoredView), false);
		if (restoredView !== url.searchParams.get('view')) syncRoute(restoredView, restoredJobId);
		if (restoredJobId && /^[0-9a-f]{8}-[0-9a-f]{4}-[1-8][0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$/i.test(restoredJobId)) {
			window.RealityLensRouteState = { view: restoredView, jobId: restoredJobId };
			document.dispatchEvent(new CustomEvent('realitylens:restore-analysis', { detail: { jobId: restoredJobId } }));
		} else {
			window.RealityLensRouteState = { view: restoredView, jobId: null };
		}
	}

	initialize();
})();
