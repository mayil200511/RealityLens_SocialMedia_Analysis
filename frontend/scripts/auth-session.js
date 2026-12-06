(() => {
	'use strict';

	const TOKEN_KEY = 'realitylens_access_token';
	let redirectStarted = false;
	let refreshPromise = null;

	function getAccessToken() { return sessionStorage.getItem(TOKEN_KEY); }
	function setAccessToken(token) {
		if (typeof token === 'string' && token) sessionStorage.setItem(TOKEN_KEY, token);
	}
	function clearAccessToken() { sessionStorage.removeItem(TOKEN_KEY); }

	function isInvalidSessionResponse(response, payload) {
		if (response?.status !== 401) return false;
		const code = payload?.error?.code;
		return code === 'invalid_token' || code === 'not_authenticated';
	}

	function isAuthPage() {
		return /(?:^|\/)auth\.html$/.test(window.location?.pathname || '');
	}

	function invalidateSession() {
		clearAccessToken();
		if (!isAuthPage() && !redirectStarted) {
			redirectStarted = true;
			window.location.replace('auth.html');
		}
	}

	function handleInvalidSession(response, payload, requestToken) {
		if (!isInvalidSessionResponse(response, payload)) return false;
		if (!requestToken || getAccessToken() !== requestToken) return false;
		invalidateSession();
		return true;
	}

	function readCookie(name) {
		if (typeof document === 'undefined') return '';
		const prefix = `${name}=`;
		for (const part of (document.cookie || '').split(';')) {
			const cookie = part.trim();
			if (cookie.startsWith(prefix)) {
				try { return decodeURIComponent(cookie.slice(prefix.length)); }
				catch (_error) { return cookie.slice(prefix.length); }
			}
		}
		return '';
	}

	async function refreshAccessToken() {
		if (refreshPromise) return refreshPromise;
		const performRefresh = async () => {
			const csrf = readCookie('realitylens_csrf');
			if (!csrf) {
				invalidateSession();
				return null;
			}
			const apiBase = (window.REALITYLENS_API_BASE || '').replace(/\/+$/, '');
			let response;
			try {
				response = await fetch(`${apiBase}/api/v1/auth/refresh`, {
					method: 'POST', credentials: 'include',
					headers: { 'Accept': 'application/json', 'X-CSRF-Token': csrf },
				});
			} catch (_error) {
				throw new Error('Could not reach RealityLens to refresh your session. Check your connection and try again.');
			}
			let payload;
			try { payload = await response.json(); }
			catch (_error) {
				if (response.status >= 500) throw new Error('RealityLens could not refresh your session. Please try again.');
				invalidateSession();
				return null;
			}
			if (response.ok && typeof payload?.data?.access_token === 'string' && payload.data.access_token) {
				setAccessToken(payload.data.access_token);
				return payload.data.access_token;
			}
			if (response.status === 401 || response.status === 403) {
				invalidateSession();
				return null;
			}
			throw new Error(payload?.error?.message || 'RealityLens could not refresh your session. Please try again.');
		};
		refreshPromise = typeof navigator !== 'undefined' && navigator.locks?.request
			? navigator.locks.request('realitylens-auth-refresh', performRefresh)
			: performRefresh();
		try { return await refreshPromise; }
		finally { refreshPromise = null; }
	}

	async function readPayload(response) {
		try {
			const copy = response.clone ? response.clone() : response;
			return await copy.json();
		} catch (_error) { return null; }
	}

	async function fetchAuthenticated(url, options = {}) {
		let token = getAccessToken();
		if (!token) {
			token = await refreshAccessToken();
			if (!token) throw new Error('Your session is no longer valid. Sign in again to continue.');
		}
		const send = accessToken => {
			const headers = { ...(options.headers || {}), Authorization: `Bearer ${accessToken}` };
			return fetch(url, { ...options, headers, credentials: 'include' });
		};
		let response = await send(token);
		if (!isInvalidSessionResponse(response, await readPayload(response))) return response;

		// A newer login in this tab wins over a stale response. Otherwise all
		// simultaneous 401s share the same refresh promise and retry once.
		const latestToken = getAccessToken();
		if (latestToken && latestToken !== token) return send(latestToken);
		const refreshedToken = await refreshAccessToken();
		if (!refreshedToken) throw new Error('Your session is no longer valid. Sign in again to continue.');
		response = await send(refreshedToken);
		if (isInvalidSessionResponse(response, await readPayload(response))) {
			invalidateSession();
			throw new Error('Your session is no longer valid. Sign in again to continue.');
		}
		return response;
	}

	async function restoreSession() {
		if (getAccessToken()) return getAccessToken();
		return refreshAccessToken();
	}

	window.RealityLensAuthSession = Object.freeze({
		TOKEN_KEY,
		getAccessToken,
		setAccessToken,
		clearAccessToken,
		isInvalidSessionResponse,
		handleInvalidSession,
		refreshAccessToken,
		restoreSession,
		fetchAuthenticated,
	});
})();
