// Write requests carry the token the server embedded in this page (X-Parlens-Token);
// a page from another site can't read it, so it can't make them.
const PARLENS_TOKEN = (document.querySelector('meta[name="parlens-token"]') || {}).content || "";
(() => {
  const nativeFetch = window.fetch.bind(window);
  window.fetch = (url, opts = {}) => {
    const method = String(opts.method || "GET").toUpperCase();
    if (PARLENS_TOKEN && method !== "GET" && method !== "HEAD") {
      opts = Object.assign({}, opts, { headers: Object.assign({}, opts.headers || {}, { "X-Parlens-Token": PARLENS_TOKEN }) });
    }
    return nativeFetch(url, opts);
  };
})();

