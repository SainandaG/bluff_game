// Where the game server lives.
// When the FastAPI server serves this page (Render, localhost, LAN) we connect to
// the same host. When the page is hosted on a static host (Vercel, Cloudflare
// Pages, Netlify) we connect to the Render backend below.
(function () {
  var BACKEND = "wss://bluff-check.onrender.com/ws";
  var staticHost = /\.(vercel\.app|pages\.dev|netlify\.app)$/.test(location.hostname);
  window.BLUFF_CONFIG = {
    wsUrl: staticHost ? BACKEND : ""
  };
})();
