// Shared helpers used by every page. Plain fetch + localStorage — no build
// step needed, so this runs directly in the browser with no npm install.

const TOKEN_KEY = "portal_token";

function getToken() {
  return localStorage.getItem(TOKEN_KEY);
}
function setToken(token) {
  localStorage.setItem(TOKEN_KEY, token);
}
function clearToken() {
  localStorage.removeItem(TOKEN_KEY);
}

async function api(path, options = {}) {
  const headers = { "Content-Type": "application/json", ...(options.headers || {}) };
  const token = getToken();
  if (token) headers["Authorization"] = `Bearer ${token}`;

  const res = await fetch(path, { ...options, headers });

  if (res.status === 401) {
    clearToken();
    window.location.href = "/login.html";
    return null;
  }

  const body = await res.json().catch(() => ({}));
  if (!res.ok) {
    throw new Error(body.error || `Request failed (${res.status})`);
  }
  return body;
}

// Redirects to login if there's no token, then resolves the current user.
// Call this at the top of every protected page.
async function requireAuth() {
  if (!getToken()) {
    window.location.href = "/login.html";
    return null;
  }
  try {
    return await api("/api/auth/me");
  } catch (e) {
    window.location.href = "/login.html";
    return null;
  }
}

function isStaff(user) {
  return user && (user.role === "staff" || user.role === "admin");
}

function logout() {
  clearToken();
  window.location.href = "/login.html";
}

function renderTopbar(user, activeHref) {
  const nav = document.getElementById("topbar-nav");
  if (!nav) return;
  const links = [];
  if (isStaff(user)) {
    links.push(["/staff.html", "Staff queue"]);
  } else {
    links.push(["/orders.html", "My orders"]);
  }
  nav.innerHTML =
    links
      .map(
        ([href, label]) =>
          `<a href="${href}" style="${href === activeHref ? "font-weight:600;color:var(--ink);text-decoration:none;" : ""}">${label}</a>`
      )
      .join("") +
    `<span class="who">${user.name} &middot; ${user.role.replace("_", " ")}</span>` +
    `<button class="small" onclick="logout()">Log out</button>`;
}

const STATUS_LABELS = {
  requested: "Requested",
  quoted: "Quoted",
  confirmed: "Confirmed",
  in_progress: "In progress",
  completed: "Completed",
  closed: "Closed",
  cancelled: "Cancelled",
  on_hold: "On hold",
};

function statusBadge(status) {
  return `<span class="badge" style="background:var(--st-${status}-bg);color:var(--st-${status}-ink)">${STATUS_LABELS[status] || status}</span>`;
}

const PAYMENT_LABELS = {
  unpaid: "Unpaid",
  partially_paid: "Partially paid",
  paid: "Paid",
  refunded: "Refunded",
};

function paymentBadge(status) {
  return `<span class="badge" style="background:var(--pay-${status}-bg);color:var(--pay-${status}-ink)">${PAYMENT_LABELS[status] || status}</span>`;
}

function formatMoney(amount, currency) {
  return `${currency || "THB"} ${Number(amount).toLocaleString(undefined, { minimumFractionDigits: 2, maximumFractionDigits: 2 })}`;
}

function formatDate(isoString) {
  if (!isoString) return "";
  const d = new Date(isoString.replace(" ", "T") + "Z");
  return d.toLocaleDateString(undefined, { year: "numeric", month: "short", day: "numeric" });
}

function escapeHtml(str) {
  const div = document.createElement("div");
  div.textContent = str ?? "";
  return div.innerHTML;
}
