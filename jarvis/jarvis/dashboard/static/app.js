const API = "../v1";
let pendingConfirmation = null;
let pendingConfirmationMeta = null;

async function request(path, options = {}) {
  const response = await fetch(`${API}${path}`, {
    headers: { "Content-Type": "application/json", ...(options.headers || {}) },
    ...options,
  });
  const body = await response.json();
  if (!response.ok) throw new Error(body.detail || response.statusText);
  return body;
}

function show(target, value) {
  document.getElementById(target).textContent = JSON.stringify(value, null, 2);
}

function setPending(outcome) {
  pendingConfirmation = outcome.pending_confirmation;
  pendingConfirmationMeta = outcome.confirmation;
  const needsStrongAuth = pendingConfirmationMeta?.required_auth === "pin_or_biometric";
  document.getElementById("strong-auth").hidden = !needsStrongAuth;
  document.getElementById("confirm").hidden = !pendingConfirmation;
  document.getElementById("credential").value = "";
}

async function refreshHealth() {
  try {
    show("health", await request("/health"));
  } catch (error) {
    show("health", { error: error.message });
  }
}

document.getElementById("kill-switch").addEventListener("click", async () => {
  const current = await request("/kill-switch");
  const updated = await request("/kill-switch", {
    method: "POST",
    body: JSON.stringify({ engaged: !current.engaged }),
  });
  show("health", updated);
  document.getElementById("kill-switch").textContent = updated.engaged
    ? "Disarm kill switch"
    : "Engage kill switch";
});

document.getElementById("verify-audit").addEventListener("click", async () => {
  show("health", await request("/audit/verify"));
});

document.getElementById("utterance-form").addEventListener("submit", async (event) => {
  event.preventDefault();
  try {
    const outcome = await request("/utterance", {
      method: "POST",
      body: JSON.stringify({ text: document.getElementById("utterance").value }),
    });
    show("result", outcome);
    setPending(outcome);
  } catch (error) {
    show("result", { error: error.message });
  }
});

document.getElementById("confirm").addEventListener("click", async () => {
  if (!pendingConfirmation) return;
  try {
    const body = { confirmed: true };
    if (pendingConfirmationMeta?.required_auth === "pin_or_biometric") {
      const method = document.getElementById("auth-method").value;
      const credential = document.getElementById("credential").value;
      if (!credential) throw new Error("Enter the PIN or biometric proof first");
      body.auth_method = method;
      if (method === "pin") body.pin = credential;
      else body.biometric_token = credential;
    }
    const outcome = await request(`/confirmations/${pendingConfirmation}`, {
      method: "POST",
      body: JSON.stringify(body),
    });
    show("result", outcome);
    setPending(outcome);
  } catch (error) {
    show("result", { error: error.message });
  }
});

refreshHealth();
