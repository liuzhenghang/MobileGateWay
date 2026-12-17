export const name = "mobile-gateway-tool-policy";
export const inject = ["tools"];

const allowed = new Set([
  "mcp__mobile_gateway__status",
  "mcp__mobile_gateway__tree_compact",
  "mcp__mobile_gateway__tree_full",
  "mcp__mobile_gateway__control",
]);

export function apply(ctx) {
  // These four tools are registered in the agent's own scope by the MCP client.
  ctx.tools.restrict({ allow: [] });
  ctx.tools.guard(({ name: toolName }) =>
    allowed.has(toolName) ? undefined : "手机预设只允许四个 Mobile Device Gateway 工具。",
  );
}
