/* Group the existing navigation without duplicating routes or platform rules. */
(() => {
  const nav = document.querySelector("#main-sidebar .nav");
  if (!nav) return;

  const groups = [];
  const icons = new Map([
    ["工作台", "i-overview"],
    ["采集与监控", "i-target"],
    ["运营与分发", "i-send"],
    ["安全与系统", "i-shield"],
  ]);
  const svgNamespace = "http://www.w3.org/2000/svg";

  function icon(id, className) {
    const svg = document.createElementNS(svgNamespace, "svg");
    svg.setAttribute("class", className);
    svg.setAttribute("aria-hidden", "true");
    const use = document.createElementNS(svgNamespace, "use");
    use.setAttribute("href", "#" + id);
    svg.append(use);
    return svg;
  }

  function createGroup(label, anchor) {
    const group = document.createElement("div");
    group.className = "sidebar-group";
    const button = document.createElement("button");
    button.type = "button";
    button.className = "sidebar-group-trigger";
    button.id = `sidebar-group-trigger-${groups.length + 1}`;
    const text = document.createElement("span");
    text.textContent = label;
    button.append(icon(icons.get(label) || "i-folder", "sidebar-group-icon"), text,
      icon("i-chevron", "sidebar-group-chevron"));

    const items = document.createElement("div");
    items.className = "sidebar-group-items";
    items.id = `sidebar-group-items-${groups.length + 1}`;
    items.setAttribute("role", "group");
    items.setAttribute("aria-labelledby", button.id);
    button.setAttribute("aria-controls", items.id);
    const open = (expanded) => {
      button.setAttribute("aria-expanded", String(expanded));
      items.hidden = !expanded;
    };
    open(true);
    button.addEventListener("click", () => open(items.hidden));
    group.append(button, items);
    nav.insertBefore(group, anchor);

    const entry = { group, button, items, open };
    groups.push(entry);
    return entry;
  }

  let section;
  for (const node of [...nav.children]) {
    if (node.matches(".nav-sep")) {
      section = createGroup(node.textContent.trim(), node);
      node.hidden = true;
    } else if (node.matches("button.navitem[data-tab]")) {
      if (!isWorkbenchRouteEnabled(node.dataset.tab)) node.classList.add("sidebar-route-disabled");
      const label = WORKBENCH_ROUTES[node.dataset.tab]?.label;
      const labelNode = node.querySelector(".nav-label");
      if (label && labelNode) labelNode.textContent = label;
      section ??= createGroup("工作台", node);
      section.items.append(node);
    } else {
      section = undefined;
    }
  }

  let previousActive;
  function syncGroups() {
    const active = nav.querySelector(".navitem.active");
    for (const { group, button, items, open } of groups) {
      const containsActive = items.contains(active);
      group.hidden = !items.querySelector(".navitem:not([hidden], .hidden, .sidebar-route-disabled)");
      button.classList.toggle("has-active-page", containsActive);
      if (containsActive && active !== previousActive) open(true);
    }
    previousActive = active;
  }

  window.addEventListener("creatorhub:layout", syncGroups);
  syncGroups();
})();
