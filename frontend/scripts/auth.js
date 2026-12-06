(() => {
	'use strict';

	const API_ROOT = `${(window.REALITYLENS_API_BASE || '').replace(/\/+$/, '')}/api/v1/auth`;
	const authSession = window.RealityLensAuthSession;
	const tabs = [...document.querySelectorAll('.auth-tab')];
	const panels = [...document.querySelectorAll('[data-panel]')];
	const errorBox = document.getElementById('authError');
	const noticeBox = document.getElementById('authNotice');
	const loginForm = document.getElementById('loginForm');
	const registerForm = document.getElementById('registerForm');
	const otpForm = document.getElementById('otpForm');
	const resendButton = document.getElementById('resendOtp');
	const otpEmailLabel = document.getElementById('otpEmailLabel');
	const loginEmail = document.getElementById('loginEmail');
	let verificationEmail = '';
	let otpPurpose = 'email-verification';
	let loginChallengeId = null;

	function clearMessages() {
		errorBox.hidden = true;
		errorBox.textContent = '';
		noticeBox.hidden = true;
		noticeBox.textContent = '';
	}

	function showError(message) {
		noticeBox.hidden = true;
		errorBox.textContent = message;
		errorBox.hidden = false;
	}

	function showNotice(message) {
		errorBox.hidden = true;
		noticeBox.textContent = message;
		noticeBox.hidden = false;
	}

	function setView(view) {
		clearMessages();
		const isOtp = view === 'otp';
		document.body.classList.toggle('otp-view', isOtp);
		for (const tab of tabs) {
			const active = !isOtp && tab.dataset.view === view;
			tab.classList.toggle('is-active', active);
			tab.setAttribute('aria-selected', String(active));
			tab.tabIndex = active ? 0 : -1;
		}
		for (const panel of panels) panel.hidden = panel.dataset.panel !== view;
		document.getElementById('authTabs').hidden = isOtp;
	}

	async function request(path, body) {
		let response;
		try {
			response = await fetch(`${API_ROOT}/${path}`, {
				method: 'POST',
				credentials: 'include',
				headers: { 'Content-Type': 'application/json', 'Accept': 'application/json' },
				body: JSON.stringify(body),
			});
		} catch (_error) {
			throw new Error('Could not reach RealityLens. Check your connection and try again.');
		}
		let payload;
		try { payload = await response.json(); }
		catch (_error) { throw new Error('RealityLens returned an unreadable response. Please try again.'); }
		if (!response.ok) {
			throw new Error(payload?.error?.message || 'The request could not be completed. Please check your details and try again.');
		}
		if (!payload || typeof payload.data !== 'object' || payload.data === null) {
			throw new Error('RealityLens returned an unexpected response. Please try again.');
		}
		return payload.data;
	}

	function setBusy(form, busy, label) {
		const button = form.querySelector('button[type="submit"]');
		if (!button) return;
		if (busy) {
			button.dataset.originalLabel = button.innerHTML;
			button.disabled = true;
			button.textContent = label;
		} else {
			button.innerHTML = button.dataset.originalLabel || button.innerHTML;
			button.disabled = false;
		}
	}

	function showLoginChallenge(data, email) {
		if (typeof data.challenge_id !== 'string' || !data.challenge_id) {
			throw new Error('RealityLens returned an unexpected sign-in challenge. Please try again.');
		}
		otpPurpose = 'login';
		loginChallengeId = data.challenge_id;
		document.getElementById('otpKicker').textContent = 'SIGN-IN VERIFICATION';
		document.getElementById('otpHeading').textContent = 'Confirm this sign-in';
		document.getElementById('otpPrompt').firstChild.textContent = 'Enter the six-digit code sent to ';
		otpEmailLabel.textContent = email;
		document.getElementById('otpSubmitButton').textContent = 'Verify and sign in';
		resendButton.textContent = 'Resend sign-in code';
		document.getElementById('backToRegister').textContent = 'Back to sign in';
		setView('otp');
		document.getElementById('otpCode').focus();
		showNotice('A sign-in code is required because another session is active. That session remains active until this code is verified.');
	}

	function prepareEmailVerification(email) {
		otpPurpose = 'email-verification';
		loginChallengeId = null;
		document.getElementById('otpKicker').textContent = 'EMAIL VERIFICATION';
		document.getElementById('otpHeading').textContent = 'Check your inbox';
		document.getElementById('otpPrompt').firstChild.textContent = 'Enter the six-digit code sent to ';
		otpEmailLabel.textContent = email;
		document.getElementById('otpSubmitButton').textContent = 'Verify Email';
		resendButton.textContent = 'Resend code';
		document.getElementById('backToRegister').textContent = 'Use a different email';
	}

	async function restoreExistingSession() {
		const token = authSession?.getAccessToken();
		if (!token) {
			if (!authSession?.restoreSession) return;
			try {
				if (!(await authSession.restoreSession())) return;
			} catch (_error) {
				showNotice('Your saved session could not be checked right now. You can sign in or try again.');
				return;
			}
		}
		// The dashboard performs the single authoritative /users/me check before
		// exposing protected views, avoiding two identical requests on sign-in.
		window.location.replace('dashboard.html');
	}

	for (const button of document.querySelectorAll('[data-view]')) {
		button.addEventListener('click', () => setView(button.dataset.view));
	}

	for (const [index, tab] of tabs.entries()) {
		tab.addEventListener('keydown', event => {
			if (!['ArrowLeft', 'ArrowRight', 'Home', 'End'].includes(event.key)) return;
			event.preventDefault();
			let nextIndex;
			if (event.key === 'Home') nextIndex = 0;
			else if (event.key === 'End') nextIndex = tabs.length - 1;
			else if (event.key === 'ArrowRight') nextIndex = (index + 1) % tabs.length;
			else nextIndex = (index - 1 + tabs.length) % tabs.length;
			const nextTab = tabs[nextIndex];
			setView(nextTab.dataset.view);
			nextTab.focus();
		});
	}

	loginForm.addEventListener('submit', async event => {
		event.preventDefault();
		clearMessages();
		if (!loginForm.reportValidity()) return;
		const form = new FormData(loginForm);
		const email = String(form.get('email')).trim();
		setBusy(loginForm, true, 'Signing in…');
		try {
			const data = await request('login', {
				email,
				password: String(form.get('password')),
			});
			if (data.status === 'otp_required') {
				loginEmail.value = email;
				showLoginChallenge(data, email);
				return;
			}
			if (typeof data.access_token !== 'string' || !data.access_token) {
				throw new Error('RealityLens returned an unexpected sign-in response. Please try again.');
			}
			if (authSession?.setAccessToken) authSession.setAccessToken(data.access_token);
			else sessionStorage.setItem('realitylens_access_token', data.access_token);
			window.location.assign('dashboard.html');
		} catch (error) {
			showError(error.message || 'Sign in could not be completed. Please try again.');
		} finally {
			setBusy(loginForm, false);
		}
	});

	registerForm.addEventListener('submit', async event => {
		event.preventDefault();
		clearMessages();
		if (!registerForm.reportValidity()) return;
		const form = new FormData(registerForm);
		verificationEmail = String(form.get('email')).trim();
		setBusy(registerForm, true, 'Creating account…');
		try {
			const data = await request('register', {
				name: String(form.get('name')).trim(),
				email: verificationEmail,
				password: String(form.get('password')),
			});
			if (typeof data.message !== 'string') throw new Error('RealityLens returned an unexpected registration response.');
			registerForm.reset();
			prepareEmailVerification(verificationEmail);
			setView('otp');
			showNotice(data.message);
			document.getElementById('otpCode').focus();
		} catch (error) {
			showError(error.message || 'Account creation could not be completed. Please try again.');
		} finally {
			setBusy(registerForm, false);
		}
	});

	otpForm.addEventListener('submit', async event => {
		event.preventDefault();
		clearMessages();
		if (!otpForm.reportValidity()) return;
		const form = new FormData(otpForm);
		setBusy(otpForm, true, 'Verifying…');
		try {
			if (otpPurpose === 'login') {
				const data = await request('login/verify', {
					challenge_id: loginChallengeId,
					otp: String(form.get('otp')).trim(),
				});
				if (typeof data.access_token !== 'string' || !data.access_token) throw new Error('RealityLens returned an unexpected sign-in response. Please try again.');
				if (authSession?.setAccessToken) authSession.setAccessToken(data.access_token);
				else sessionStorage.setItem('realitylens_access_token', data.access_token);
				window.location.assign('dashboard.html');
			} else {
				const data = await request('verify-email', {
					email: verificationEmail,
					otp: String(form.get('otp')).trim(),
				});
				if (!data.user || data.user.is_verified !== true) throw new Error('RealityLens could not confirm this verification. Please try again.');
				otpForm.reset();
				loginEmail.value = verificationEmail;
				verificationEmail = '';
				setView('login');
				showNotice('Email verified. Sign in with your email and password to continue.');
				loginForm.querySelector('[name="password"]').focus();
			}
		} catch (error) {
			showError(error.message || 'Verification could not be completed. Check the code and try again.');
		} finally {
			setBusy(otpForm, false);
		}
	});

	resendButton.addEventListener('click', async () => {
		clearMessages();
		resendButton.disabled = true;
		try {
			const data = otpPurpose === 'login'
				? await request('login/resend', { challenge_id: loginChallengeId })
				: await request('resend-otp', { email: verificationEmail });
			if (typeof data.message !== 'string') throw new Error('RealityLens returned an unexpected resend response.');
			showNotice(data.message);
		} catch (error) {
			showError(error.message || 'A new code could not be requested. Please try again.');
		} finally {
			resendButton.disabled = false;
		}
	});

	document.getElementById('backToRegister').addEventListener('click', () => {
		if (otpPurpose === 'login') {
			loginChallengeId = null;
			otpForm.reset();
			setView('login');
			showNotice('Enter your password to request a new sign-in code.');
			return;
		}
		verificationEmail = '';
		otpForm.reset();
		setView('register');
	});

	setView('login');
	restoreExistingSession();
})();
