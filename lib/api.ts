"use client";
/**
 * lib/api.ts — single API client for the MedAI backend.
 * - Base URL: NEXT_PUBLIC_API_URL (falls back to the current Back4App URL)
 * - Auth: JWT token in localStorage ("medai_token"), sent as Bearer header
 * - On 401: clears session and redirects to /login?next=...
 */

// Backend URL comes from NEXT_PUBLIC_API_URL (set in Vercel → Settings → Environment
// Variables, then redeploy). A new variable name is used on purpose: the old
// NEXT_PUBLIC_BACKEND_URL in Vercel holds a stale Back4App URL. The literal below is
// only a fallback so the site keeps working until the variable is set.
const DEFAULT_BACKEND_URL = "https://fypbackend-o1jtqrg0.b4a.run";
export const BACKEND_URL = (process.env.NEXT_PUBLIC_API_URL || DEFAULT_BACKEND_URL).replace(/\/+$/, "");
const TOKEN_KEY = "medai_token";
const USER_KEY = "medai_user";

export interface AuthUser {
  id: number;
  email: string;
  full_name: string;
  age: string;
  gender: string;
}

// ── Token helpers ──
export function getToken(): string | null {
  if (typeof window === "undefined") return null;
  return localStorage.getItem(TOKEN_KEY);
}

export function setSession(token: string, user: AuthUser) {
  localStorage.setItem(TOKEN_KEY, token);
  localStorage.setItem(USER_KEY, JSON.stringify(user));
  window.dispatchEvent(new Event("medai-auth"));
}

export function getUser(): AuthUser | null {
  if (typeof window === "undefined") return null;
  try {
    const raw = localStorage.getItem(USER_KEY);
    return raw ? (JSON.parse(raw) as AuthUser) : null;
  } catch {
    return null;
  }
}

export function clearSession() {
  localStorage.removeItem(TOKEN_KEY);
  localStorage.removeItem(USER_KEY);
  window.dispatchEvent(new Event("medai-auth"));
}

/** Fetch with auth header; auto-logout + redirect on 401 (unless opts.skipAuthRedirect). */
export const OFFLINE_MESSAGE =
  "Can't reach the MedAI server right now — it may be restarting. Refresh the page (Ctrl+F5) and try again in a minute.";

export async function apiFetch(
  path: string,
  opts: RequestInit & { skipAuthRedirect?: boolean } = {}
): Promise<Response> {
  const token = getToken();
  const headers = new Headers(opts.headers || {});
  if (token && !headers.has("Authorization")) headers.set("Authorization", `Bearer ${token}`);
  let res: Response;
  try {
    res = await fetch(`${BACKEND_URL}${path}`, { ...opts, headers });
  } catch {
    // Network error ("Failed to fetch"): server asleep, restarting, or its address changed.
    throw new Error(OFFLINE_MESSAGE);
  }
  if (res.status === 401 && !opts.skipAuthRedirect) {
    clearSession();
    if (typeof window !== "undefined") {
      const next = encodeURIComponent(window.location.pathname + window.location.search);
      window.location.href = `/login?next=${next}&expired=1`;
    }
  }
  return res;
}

// ── Activity log (har user action backend pe save — ambulance, search, directions) ──
export interface ActivityItem { id: number; kind: string; detail: string; created_at: string; }

/** Fire-and-forget — logging must never break the actual user action. */
export async function logActivity(kind: string, detail: string): Promise<void> {
  try {
    await apiJson("/activity", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ kind, detail }),
      skipAuthRedirect: true,
    });
  } catch {
    /* ignore — best effort */
  }
}

export async function getActivity(limit = 50): Promise<ActivityItem[]> {
  const d = await apiJson<{ activities: ActivityItem[] }>(`/activity/me?limit=${limit}`);
  return d.activities;
}

/** JSON helper — throws Error(message) with detail from backend. */
export async function apiJson<T = any>(path: string, opts: RequestInit & { skipAuthRedirect?: boolean } = {}): Promise<T> {
  const headers = new Headers(opts.headers || {});
  if (opts.body && typeof opts.body === "string" && !headers.has("Content-Type")) {
    headers.set("Content-Type", "application/json");
  }
  const res = await apiFetch(path, { ...opts, headers });
  const data = await res.json().catch(() => ({}));
  if (!res.ok) {
    const detail = (data as any)?.detail ?? (data as any)?.message;
    const msg =
      typeof detail === "string" ? detail : detail?.message || `Request failed (${res.status})`;
    const err = new Error(msg) as Error & { status?: number; data?: any };
    err.status = res.status;
    err.data = data;
    throw err;
  }
  return data as T;
}
