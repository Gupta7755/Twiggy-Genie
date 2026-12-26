// Shared by every page: calling the API, logging out, and the login and profile forms.
"use strict";

async function api(method, url, body) {
  const response = await fetch(url, {
    method,
    headers: body ? { "Content-Type": "application/json" } : {},
    body: body ? JSON.stringify(body) : undefined,
  });
  if (response.status === 401 && !url.startsWith("/api/auth/")) location.href = "/login";
  const data = await response.json().catch(() => ({}));
  if (!response.ok) {
    const error = new Error(data.hint || "Please check what you entered and try again.");
    error.code = data.code;
    throw error;
  }
  return data;
}

for (const button of document.querySelectorAll("[data-logout]")) {
  button.addEventListener("click", async () => {
    await api("POST", "/api/auth/logout");
    location.href = "/login";
  });
}

function onSubmit(form, work) {
  form?.addEventListener("submit", async (event) => {
    event.preventDefault();
    const button = form.querySelector("button.main");
    const problem = form.querySelector(".problem");
    problem.hidden = true;
    button.disabled = true;
    try {
      await work(new FormData(form));
    } catch (error) {
      problem.textContent = error.message;
      problem.hidden = false;
    }
    button.disabled = false;
  });
}

const login = document.getElementById("login");
onSubmit(login, async (data) => {
  await api("POST", login.dataset.url, { email: data.get("email"), password: data.get("password") });
  location.href = "/";
});

const profile = document.getElementById("profile");
onSubmit(profile, async (data) => {
  const other = data.get("other").split(",").map((name) => name.trim()).filter(Boolean);
  await api("PUT", "/api/profile", {
    diet: data.get("diet"),
    allergens: [...data.getAll("allergens"), ...other],
    city: data.get("city"),
    address: data.get("address") || null,
    budget: Number(data.get("budget")) || null,
  });
  if (document.querySelector(".token")) profile.querySelector(".saved").textContent = "Saved.";
  else location.href = "/";
});

document.getElementById("new-token")?.addEventListener("click", async () => {
  const status = document.getElementById("token-status");
  try {
    const { token } = await api("POST", "/api/profile/mcp-token");
    document.querySelector("#token .secret").textContent = token;
    document.getElementById("token").hidden = false;
    status.textContent = "Any older token has stopped working.";
  } catch (error) {
    status.textContent = error.message;
  }
});

document.getElementById("delete-token")?.addEventListener("click", async () => {
  await api("DELETE", "/api/profile/mcp-token");
  document.getElementById("token").hidden = true;
  document.getElementById("token-status").textContent = "Token revoked.";
});
