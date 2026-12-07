export const routes = ["chat", "projects", "agents", "settings"];

export function route() {
  const name = location.hash.slice(1).split(/[?#&]/, 1)[0].replace(/^\//, "");
  return routes.includes(name) ? name : location.pathname === "/projects" ? "projects" : "chat";
}
