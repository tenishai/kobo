// A room with its own sign-in answers a request that has no session with a
// 401 that names the sign-in page (`{"sign_in": "/auth/login"}`). A page load
// is redirected by the server; a session that ends while the page is open is
// first seen here, by whichever request runs next. This sends the browser to
// sign in and back to the page it was on. A room behind an identity proxy
// alone never answers this way, so nothing changes there.

/** The sign-in page a 401 names, or null when it names none inside the room. */
async function signInPath(response: Response): Promise<string | null> {
  try {
    const body: unknown = await response.clone().json();
    const path = (body as { sign_in?: unknown } | null)?.sign_in;
    return typeof path === "string" && path.startsWith("/") && !path.startsWith("//") ? path : null;
  } catch {
    return null;
  }
}

export function installSignInRedirect(win: Window & typeof globalThis = window): void {
  const send = win.fetch.bind(win);
  let leaving = false;
  win.fetch = async (...args: Parameters<typeof fetch>) => {
    const response = await send(...args);
    const sameOrigin = !response.url || new URL(response.url, win.location.href).origin === win.location.origin;
    if (response.status === 401 && sameOrigin && !leaving) {
      const path = await signInPath(response);
      if (path) {
        leaving = true;
        const here = win.location.pathname + win.location.search + win.location.hash;
        win.location.assign(`${path}?next=${encodeURIComponent(here)}`);
      }
    }
    return response;
  };
}
