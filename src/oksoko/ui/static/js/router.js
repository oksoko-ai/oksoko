export const routes = ["chat", "jobs", "projects", "agents", "settings"];

export function route() {
  const name = location.hash.slice(1).split(/[?#&]/, 1)[0].replace(/^\//, "");
  return routes.includes(name) ? name : location.pathname === "/projects" ? "projects" : "chat";
}

export const routeParam = key => new URLSearchParams(location.hash.split("?")[1] || "").get(key);
export const agentLink = id => "#/agents?" + new URLSearchParams({id});
