import {
  type BuildSystemPromptOptions,
  type ExtensionAPI,
} from "@earendil-works/pi-coding-agent";

const DEFAULT_TOOLS = ["read", "bash", "edit", "write"];

function buildToolsSection(options: BuildSystemPromptOptions): string {
  const selected = options.selectedTools ?? DEFAULT_TOOLS;
  const hidden = new Set(options.hiddenTools ?? []);
  const declared = selected.filter((name) => !hidden.has(name));
  const snippets = options.toolSnippets ?? {};
  const visible = declared.filter((name) => Boolean(snippets[name]));
  const list =
    visible.length > 0
      ? visible.map((name) => `- ${name}: ${snippets[name]}`).join("\n")
      : "(none)";
  return `${list}\n\nAdditional tools may be available.`;
}

function buildRulesSection(options: BuildSystemPromptOptions): string {
  const selected = options.selectedTools ?? DEFAULT_TOOLS;
  const hidden = new Set(options.hiddenTools ?? []);
  const declared = selected.filter((name) => !hidden.has(name));
  const toolGuidelines = options.toolGuidelines ?? {};

  const rules: string[] = [];
  const seen = new Set<string>();
  const addRule = (rule: string) => {
    const normalized = rule.trim();
    if (!normalized || seen.has(normalized)) return;
    seen.add(normalized);
    rules.push(normalized);
  };

  if (
    declared.includes("bash") &&
    !declared.includes("grep") &&
    !declared.includes("find") &&
    !declared.includes("ls")
  ) {
    addRule("Use bash for file operations like ls, rg, find");
  }
  for (const name of declared) {
    for (const guideline of toolGuidelines[name] ?? []) addRule(guideline);
  }
  for (const guideline of options.promptGuidelines ?? []) addRule(guideline);
  addRule("Be concise in your responses");
  addRule("Show file paths clearly when working with files");

  return rules.map((rule) => `- ${rule}`).join("\n");
}

export default function systemPromptExtension(pi: ExtensionAPI) {
  pi.on("before_agent_start", (event) => {
    if (!event.systemPromptOptions.customPrompt) return;

    // Populate Pi's structured sections instead of returning `systemPrompt`
    // (which sets `forceSystemPrompt` and swallows sections added by later
    // extensions such as codemode, session-context, and pi-bitter-memory).
    event.systemPromptOptions.sections.tools = buildToolsSection(
      event.systemPromptOptions,
    );
    event.systemPromptOptions.sections.rules = buildRulesSection(
      event.systemPromptOptions,
    );
  });
}
