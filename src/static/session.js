// Endast webblägets API svarar 401 när sessionen har gått ut.
const sessionNotice = document.querySelector("#sessionNotice");
const sessionExpired = () => !sessionNotice.classList.contains("hidden");
function sessionAllows(status) {
  if (status !== 401) return true;
  sessionNotice.classList.remove("hidden");
  return false;
}
function sessionRestored() {
  sessionNotice.classList.add("hidden");
}
