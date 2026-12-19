// Vendor marks for the integration catalog. Simple Icons (CC0) supplies the
// brand paths it carries; the brands that asked to be removed from it (AWS,
// Azure, Wiz) get a tile in their brand colour with their initials instead
// of a hand-drawn copy of their logo. Self-hosted models is nobody's brand:
// a plain ring in the ink colour.
import {
  siAirtable,
  siAtlassian,
  siCircleci,
  siCloudflare,
  siDatadog,
  siFastly,
  siGithub,
  siGooglecloud,
  siGoogledrive,
  siHuggingface,
  siIntercom,
  siLinear,
  siNotion,
  siOkta,
  siPosthog,
  siPostman,
  siSlack,
  siStripe,
  siSupabase,
  siZapier,
} from "simple-icons";

export type VendorMark =
  | { kind: "path"; path: string; hex: string; title: string }
  | { kind: "initials"; text: string; hex: string };

const PATHS: Record<string, { path: string; hex: string; title: string }> = {
  atlassian: siAtlassian,
  datadog: siDatadog,
  fastly: siFastly,
  // GitHub's brand colour is near-black; it is drawn in the ink colour so it
  // stays visible in dark mode.
  github: { ...siGithub, hex: "" },
  gcp: siGooglecloud,
  gworkspace: siGoogledrive,
  okta: siOkta,
  slack: siSlack,
  // Vendors the room lists by name (`kobo_api.mcp_vendors`), keyed by the id there. The
  // near-black brands are drawn in the ink colour, like GitHub. A listed vendor the icon
  // set does not carry gets the first letter of its name.
  airtable: siAirtable,
  circleci: { ...siCircleci, hex: "" },
  cloudflare: siCloudflare,
  "hugging-face": siHuggingface,
  intercom: { ...siIntercom, hex: "" },
  linear: siLinear,
  notion: { ...siNotion, hex: "" },
  posthog: { ...siPosthog, hex: "" },
  postman: siPostman,
  stripe: siStripe,
  supabase: siSupabase,
  zapier: siZapier,
  // A plain mark, no brand: a ring (the outer circle wound one way, the inner the other).
  "self-hosted": { path: "M12 3a9 9 0 1 1 0 18a9 9 0 1 1 0-18zm0 4a5 5 0 1 0 0 10a5 5 0 1 0 0-10z", hex: "", title: "Self-hosted models" },
};

const INITIALS: Record<string, { text: string; hex: string }> = {
  aws: { text: "aws", hex: "#FF9900" },
  azure: { text: "Az", hex: "#0078D4" },
  wiz: { text: "W", hex: "#0254EC" },
  amplitude: { text: "A", hex: "#1E61F0" },
};

export function vendorMark(id: string, name: string): VendorMark {
  const p = PATHS[id];
  if (p) return { kind: "path", path: p.path, hex: p.hex, title: p.title };
  const i = INITIALS[id];
  if (i) return { kind: "initials", ...i };
  return { kind: "initials", text: name.slice(0, 1), hex: "" };
}
