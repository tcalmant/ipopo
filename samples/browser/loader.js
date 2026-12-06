// Loads Pyodide, the iPOPO wheel and the Python files of the sample, then
// starts the framework from the event loop of the page.
//
// Query parameters:
//   pyodide=<url>  folder of the Pyodide distribution (default: PYODIDE_URL)
//   wheel=<url>    the iPOPO wheel (default: IPOPO_WHEEL)
//   jspi=0         hides JavaScript Promise Integration, as in a browser without it

// The CDN folder of Pyodide 314.0.8, as built by its pyodide.mjs
const PYODIDE_URL = "https://cdn.jsdelivr.net/pyodide/v314.0.8/full/";
// Built by "uv build --wheel -o samples/browser/dist" (see README.rst)
const IPOPO_WHEEL = "dist/ipopo-3.3.0-py3-none-any.whl";
// The Python files of the sample, next to this page
const SAMPLE_FILES = ["app.py", "greetings.py"];

const params = new URLSearchParams(location.search);
const status = document.getElementById("status");

function absolute(url, folder = false) {
  const href = new URL(url, location.href).href;
  return folder && !href.endsWith("/") ? `${href}/` : href;
}

async function main() {
  if (params.get("jspi") === "0") {
    delete WebAssembly.Suspending;
    delete WebAssembly.promising;
  }
  const jspi = typeof WebAssembly.Suspending === "function";
  const indexURL = absolute(params.get("pyodide") ?? PYODIDE_URL, true);

  status.textContent = `Loading Pyodide from ${indexURL}`;
  const { loadPyodide } = await import(`${indexURL}pyodide.mjs`);
  // The wheel is loaded while Pyodide starts, without micropip nor index.
  // Its dependencies are not resolved: jsonrpclib-pelix is not needed here.
  const pyodide = await loadPyodide({
    indexURL,
    packages: [absolute(params.get("wheel") ?? IPOPO_WHEEL)],
  });

  pyodide.FS.mkdirTree("/sample");
  for (const name of SAMPLE_FILES) {
    const response = await fetch(name);
    if (!response.ok) throw new Error(`${name}: HTTP ${response.status}`);
    pyodide.FS.writeFile(`/sample/${name}`, await response.text());
  }

  // runPythonAsync(): start() runs on the event loop of the page
  await pyodide.runPythonAsync(`
import sys
sys.path.insert(0, "/sample")
import app
await app.start()
`);
  status.textContent = `Pyodide ${pyodide.version}, JSPI ${jspi ? "on" : "off"}: framework started`;
}

main().catch((error) => {
  status.textContent = `Error: ${error}`;
  console.error(error);
});
