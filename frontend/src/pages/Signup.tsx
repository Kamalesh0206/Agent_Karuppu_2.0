import React, { useState } from 'react';
import { useNavigate, Link } from 'react-router-dom';
import axios from 'axios';
import {
  API_URL,
  PRIMARY_BACKEND_URL,
  PRIMARY_FRONTEND_URL,
  classifyApiError,
  getDefaultApiUrl,
  hasCustomApiUrl,
  isFrontendUrl,
  normalizeApiUrl,
  setCustomApiUrl,
  validateBackendHealth
} from '../config.ts';
import { motion } from 'framer-motion';
import BrandLogo from '../components/BrandLogo';

export default function Signup() {
  const navigate = useNavigate();
  const [fullName, setFullName] = useState('');
  const [email, setEmail] = useState('');
  const [mobileNumber, setMobileNumber] = useState('');
  const [username, setUsername] = useState('');
  const [password, setPassword] = useState('');
  const [error, setError] = useState('');
  const [success, setSuccess] = useState(false);
  const [loading, setLoading] = useState(false);

  // Mobile & Production API Configuration States
  const [showApiConfig, setShowApiConfig] = useState(isFrontendUrl(API_URL));
  const [customUrlInput, setCustomUrlInput] = useState(isFrontendUrl(API_URL) ? '' : API_URL);
  const [healthTesting, setHealthTesting] = useState(false);
  const [healthResult, setHealthResult] = useState<string | null>(null);

  const defaultApiUrl = getDefaultApiUrl();
  const isCustomUrlActive = hasCustomApiUrl();

  let normalizedInputUrl = '';
  let inputUrlError = '';
  try {
    normalizedInputUrl = normalizeApiUrl(customUrlInput);
  } catch (err: any) {
    inputUrlError = err?.message || 'Invalid URL';
  }
  const hasUnsavedApiUrl =
    Boolean(customUrlInput.trim()) && (Boolean(inputUrlError) || normalizedInputUrl !== API_URL);

  const handleTestAndSaveApi = async () => {
    setHealthTesting(true);
    setHealthResult(null);

    const check = await validateBackendHealth(customUrlInput);
    if (check.normalizedUrl) {
      setCustomUrlInput(check.normalizedUrl);
    }
    if (check.valid) {
      setHealthResult(`${check.message} Saving & Reloading...`);
      setTimeout(() => {
        setCustomApiUrl(check.normalizedUrl);
      }, 800);
    } else {
      setHealthResult(check.error || "❌ Backend server unavailable.");
    }
    setHealthTesting(false);
  };

  const handleResetApiUrl = () => {
    setCustomApiUrl('');
  };

  const handleSubmit = async (e: React.FormEvent) => {
    e.preventDefault();
    if (!fullName || !username || !password || (!email && !mobileNumber)) {
      setError("Please fill in required fields. You must provide an email or mobile number.");
      return;
    }

    if (isFrontendUrl(API_URL)) {
      setError(`Incorrect API Server URL. ${API_URL} points to the frontend static application instead of your FastAPI backend server (${PRIMARY_BACKEND_URL}). Please configure your backend server URL below.`);
      setShowApiConfig(true);
      return;
    }

    setError('');
    setLoading(true);

    const signupEndpoints = [
      `${API_URL}/signup`,
      `${API_URL}/auth/register`,
      `${API_URL}/register`
    ];

    let response: any = null;
    let lastErr: any = null;

    for (const endpoint of signupEndpoints) {
      try {
        console.log(`[Auth Registration] Initiating POST request to ${endpoint}`);
        const res = await axios.post(endpoint, {
          full_name: fullName.trim(),
          email: email ? email.trim() : null,
          mobile_number: mobileNumber ? mobileNumber.trim() : null,
          username: username.trim(),
          password
        }, {
          headers: { Accept: 'application/json', 'Content-Type': 'application/json' },
          timeout: 15000
        });

        if (typeof res.data === 'string' && (res.data.includes('<!DOCTYPE') || res.data.includes('<html'))) {
          throw new Error("HTML_RESPONSE_DETECTED");
        }

        response = res;
        break; // Success!
      } catch (err: any) {
        lastErr = err;
        if (err.response?.status !== 404) {
          break;
        }
      }
    }

    if (response && response.data) {
      console.log("[Auth Registration] Registration successful.");
      setSuccess(true);
      setTimeout(() => navigate('/login'), 3500);
    } else {
      const err = lastErr || {};
      const classified = classifyApiError(err, API_URL);
      console.error("[Auth Registration Error]", {
        url: `${API_URL}/signup`,
        status: err.response?.status,
        kind: classified.kind,
        code: err.code
      });

      let msg = "Failed to sign up. Please try again.";
      const status = err.response?.status;
      const detail = err.response?.data?.detail;

      if (classified.kind === 'html_response') {
        msg = classified.message;
        setShowApiConfig(true);
      } else if (typeof detail === 'string' && detail) {
        msg = detail;
      } else if (status === 400) {
        msg = "Validation failed. Username, email, or mobile number already exists or is invalid.";
      } else if (
        classified.kind === 'not_found' ||
        classified.kind === 'rate_limit' ||
        classified.kind === 'server_error' ||
        classified.kind === 'timeout' ||
        classified.kind === 'cors_or_network'
      ) {
        msg = `${classified.message} (Active API URL: ${API_URL})`;
        setShowApiConfig(true);
      }

      setError(msg);
    }

    setLoading(false);
  };

  return (
    <div className="min-h-screen flex items-center justify-center bg-radial from-slate-900 to-slate-950 p-4">
      <motion.div 
        initial={{ opacity: 0, y: 20 }}
        animate={{ opacity: 1, y: 0 }}
        transition={{ duration: 0.5 }}
        className="w-full max-w-md glass-panel p-8 rounded-3xl border border-slate-800 shadow-2xl relative overflow-hidden"
      >
        <div className="absolute -top-24 -left-24 w-48 h-48 bg-purple-500/10 rounded-full blur-3xl" />
        <div className="absolute -bottom-24 -right-24 w-48 h-48 bg-pink-500/10 rounded-full blur-3xl" />

        <div className="text-center mb-6 relative">
          <BrandLogo size="hero" className="mx-auto mb-4" />
          <h2 className="text-3xl font-black font-outfit text-slate-100 mb-2">Create Account</h2>
          <p className="text-sm text-slate-400">Join The NexRevo AI network</p>
        </div>

        {error && (
          <motion.div 
            initial={{ opacity: 0, scale: 0.95 }}
            animate={{ opacity: 1, scale: 1 }}
            className="mb-6 p-4 rounded-xl bg-red-500/10 border border-red-500/20 text-red-400 text-sm font-semibold space-y-2"
          >
            <p>{error}</p>
            <button
              type="button"
              onClick={() => setShowApiConfig(!showApiConfig)}
              className="text-xs text-purple-400 hover:text-purple-300 underline font-bold cursor-pointer block"
            >
              {showApiConfig ? "Hide API Configuration" : "⚙ Configure Backend API Endpoint URL"}
            </button>
          </motion.div>
        )}

        {showApiConfig && (
          <div className="mb-6 p-4 rounded-2xl bg-slate-950/90 border border-purple-500/30 space-y-3 relative shadow-2xl">
            <div className="flex items-center justify-between gap-2 text-xs font-bold text-slate-300 flex-wrap">
              <span>FastAPI Backend Server Target</span>
              <span className="text-[10px] text-purple-400 font-mono break-all">Active: {API_URL}</span>
            </div>
            <p className="text-[11px] text-slate-400">
              Enter your FastAPI backend URL (default: <span className="font-mono text-slate-300">{defaultApiUrl}</span>; frontend is <span className="font-mono text-slate-300">{PRIMARY_FRONTEND_URL}</span>):
            </p>
            <div className="flex gap-2">
              <input
                type="text"
                value={customUrlInput}
                onChange={(e) => setCustomUrlInput(e.target.value)}
                placeholder={`${PRIMARY_BACKEND_URL} or http://127.0.0.1:8000`}
                className="flex-1 px-3 py-2 text-xs rounded-xl bg-slate-900 border border-slate-800 text-slate-200 outline-none focus:border-purple-500 font-mono"
              />
              <button
                type="button"
                onClick={handleTestAndSaveApi}
                disabled={healthTesting}
                className="px-3 py-2 bg-purple-500 hover:bg-purple-400 text-slate-950 text-xs font-bold rounded-xl cursor-pointer disabled:opacity-50 shrink-0"
              >
                {healthTesting ? "Testing..." : "Test & Save"}
              </button>
            </div>
            {hasUnsavedApiUrl && (
              <p className="text-[11px] font-mono text-amber-400 leading-relaxed">
                Unsaved URL in field — signup requests still use {API_URL} until "Test & Save" succeeds.
              </p>
            )}
            {isCustomUrlActive && (
              <button
                type="button"
                onClick={handleResetApiUrl}
                className="text-[11px] text-slate-400 hover:text-purple-300 underline font-semibold cursor-pointer"
              >
                Reset to default ({defaultApiUrl})
              </button>
            )}
            {healthResult && (
              <p className={`text-[11px] font-mono leading-relaxed ${healthResult.includes("✅") ? "text-green-400" : "text-red-400"}`}>
                {healthResult}
              </p>
            )}
          </div>
        )}

        {success && (
          <motion.div 
            initial={{ opacity: 0, scale: 0.95 }}
            animate={{ opacity: 1, scale: 1 }}
            className="mb-6 p-4 rounded-xl bg-green-500/10 border border-green-500/20 text-green-400 text-sm font-semibold leading-relaxed"
          >
            Registration successful! Your account is pending Super Admin approval. Redirecting to login page...
          </motion.div>
        )}

        {!success && (
          <form onSubmit={handleSubmit} className="space-y-4 relative">
            <div>
              <label className="block text-xs font-bold uppercase tracking-wider text-slate-400 mb-1.5">Full Name *</label>
              <input
                type="text"
                required
                value={fullName}
                onChange={(e) => setFullName(e.target.value)}
                placeholder="e.g. John Doe"
                className="w-full px-4 py-2.5 rounded-xl bg-slate-900/50 border border-slate-800 focus:border-purple-500/50 focus:ring-1 focus:ring-purple-500/50 outline-none text-slate-200 text-sm transition-all placeholder:text-slate-600"
              />
            </div>

            <div>
              <label className="block text-xs font-bold uppercase tracking-wider text-slate-400 mb-1.5">Email Address</label>
              <input
                type="email"
                value={email}
                onChange={(e) => setEmail(e.target.value)}
                placeholder="john@example.com"
                className="w-full px-4 py-2.5 rounded-xl bg-slate-900/50 border border-slate-800 focus:border-purple-500/50 focus:ring-1 focus:ring-purple-500/50 outline-none text-slate-200 text-sm transition-all placeholder:text-slate-600"
              />
            </div>

            <div>
              <label className="block text-xs font-bold uppercase tracking-wider text-slate-400 mb-1.5">Mobile Number</label>
              <input
                type="tel"
                value={mobileNumber}
                onChange={(e) => setMobileNumber(e.target.value)}
                placeholder="+1234567890"
                className="w-full px-4 py-2.5 rounded-xl bg-slate-900/50 border border-slate-800 focus:border-purple-500/50 focus:ring-1 focus:ring-purple-500/50 outline-none text-slate-200 text-sm transition-all placeholder:text-slate-600"
              />
            </div>

            <div>
              <label className="block text-xs font-bold uppercase tracking-wider text-slate-400 mb-1.5">Username *</label>
              <input
                type="text"
                required
                value={username}
                onChange={(e) => setUsername(e.target.value)}
                placeholder="e.g. johndoe"
                className="w-full px-4 py-2.5 rounded-xl bg-slate-900/50 border border-slate-800 focus:border-purple-500/50 focus:ring-1 focus:ring-purple-500/50 outline-none text-slate-200 text-sm transition-all placeholder:text-slate-600"
              />
            </div>

            <div>
              <label className="block text-xs font-bold uppercase tracking-wider text-slate-400 mb-1.5">Password *</label>
              <input
                type="password"
                required
                value={password}
                onChange={(e) => setPassword(e.target.value)}
                placeholder="••••••••••••"
                className="w-full px-4 py-2.5 rounded-xl bg-slate-900/50 border border-slate-800 focus:border-purple-500/50 focus:ring-1 focus:ring-purple-500/50 outline-none text-slate-200 text-sm transition-all placeholder:text-slate-600"
              />
            </div>

            <button
              type="submit"
              disabled={loading}
              className="w-full py-4 rounded-xl font-bold text-slate-950 gradient-btn shadow-lg shadow-purple-500/20 hover:shadow-purple-500/30 flex items-center justify-center cursor-pointer transition-all duration-300 disabled:opacity-50 mt-2"
            >
              {loading ? (
                <svg className="animate-spin h-5 w-5 text-slate-950" fill="none" viewBox="0 0 24 24">
                  <circle className="opacity-25" cx="12" cy="12" r="10" stroke="currentColor" strokeWidth="4" />
                  <path className="opacity-75" fill="currentColor" d="M4 12a8 8 0 018-8V0C5.373 0 0 5.373 0 12h4zm2 5.291A7.962 7.962 0 014 12H0c0 3.042 1.135 5.824 3 7.938l3-2.647z" />
                </svg>
              ) : "Create Account"}
            </button>
          </form>
        )}

        <div className="mt-4 text-center">
          <button
            type="button"
            onClick={() => setShowApiConfig(!showApiConfig)}
            className="text-xs text-slate-500 hover:text-purple-400 font-semibold cursor-pointer transition-colors"
          >
            ⚙ Change/Configure Target Backend API URL
          </button>
        </div>

        <div className="mt-6 text-center text-sm text-slate-400 relative">
          <span>Already have an account? </span>
          <Link to="/login" className="text-purple-400 font-bold hover:underline">Sign In</Link>
        </div>
      </motion.div>
    </div>
  );
}
