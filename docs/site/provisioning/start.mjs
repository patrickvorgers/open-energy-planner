const INVALID_SOURCE = "Use an HTTPS GitHub repository or /tree/branch URL without credentials, queries or fragments.";
const GITHUB_PATH_NAME = /^[\w.-]+$/;

function githubSource(value) {
  const source = new URL(value.trim());
  if (source.protocol !== "https:" || source.hostname !== "github.com" || source.port) {
    throw new Error(INVALID_SOURCE);
  }
  if (source.username || source.password || source.search || source.hash) {
    throw new Error(INVALID_SOURCE);
  }
  return source;
}

function repositoryTarget(path) {
  const [owner, rawName = "", route, ...segments] = path.slice(1).replace(/\/$/, "").split("/");
  if (!GITHUB_PATH_NAME.test(owner) || !GITHUB_PATH_NAME.test(rawName)) {
    throw new Error(INVALID_SOURCE);
  }
  const name = rawName.replace(/\.git$/, "");
  if (!name) throw new Error("Enter a repository name.");
  const repository = "https://github.com/" + owner + "/" + name;
  if (route === undefined) return {repository, branch: ""};
  if (route !== "tree") throw new Error(INVALID_SOURCE);
  const branch = decodeURIComponent(segments.join("/"));
  if (branch.split("/").includes("")) throw new Error(INVALID_SOURCE);
  return {repository, branch};
}

export function launchUrl(value) {
  const {repository, branch} = repositoryTarget(githubSource(value).pathname);
  const command = "vscode://vscode.git/clone?url=" + encodeURIComponent(repository) +
    (branch ? "&ref=" + encodeURIComponent(branch) : "");
  return "https://vscode.dev/redirect?url=" + encodeURIComponent(command);
}

const input = document.querySelector("#repository");
const link = document.querySelector("#launch");
const error = document.querySelector("#error");
function update() {
  try {
    link.href = launchUrl(input.value);
    link.setAttribute("aria-disabled", "false");
    input.setAttribute("aria-invalid", "false");
    error.hidden = true;
  } catch {
    link.removeAttribute("href");
    link.setAttribute("aria-disabled", "true");
    input.setAttribute("aria-invalid", "true");
    error.textContent = "Enter an HTTPS github.com repository or branch URL without credentials, query parameters or fragments.";
    error.hidden = false;
  }
}
input.addEventListener("input", update);
link.addEventListener("click", event => {
  if (link.getAttribute("aria-disabled") === "true") event.preventDefault();
});
update();
