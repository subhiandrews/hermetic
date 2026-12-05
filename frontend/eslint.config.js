import js from "@eslint/js";
import reactHooks from "eslint-plugin-react-hooks";
import globals from "globals";
import tseslint from "typescript-eslint";

// Run records are untrusted: request and response bodies come from the service under test, and
// logs from whatever it printed. They are rendered only as React text children. These rules keep
// anything that turns a string into markup or code out of the app (src/test/safety.test.ts checks
// the same, and the built page's policy).
const NO_MARKUP = [
  {
    selector: "JSXAttribute[name.name='dangerouslySetInnerHTML']",
    message: "Never render API data as markup.",
  },
  { selector: "Identifier[name='dangerouslySetInnerHTML']", message: "Never render API data as markup." },
  { selector: "Identifier[name='innerHTML']", message: "Never build markup from strings." },
  { selector: "Identifier[name='outerHTML']", message: "Never build markup from strings." },
  { selector: "Identifier[name='insertAdjacentHTML']", message: "Never build markup from strings." },
  { selector: "Identifier[name='srcdoc']", message: "Never build markup from strings." },
  { selector: "Identifier[name='srcDoc']", message: "Never build markup from strings." },
  // The React form of the attribute is a JSXIdentifier, which `Identifier` does not match.
  { selector: "JSXAttribute[name.name='srcDoc']", message: "Never build markup from strings." },
  {
    selector:
      "MemberExpression[computed=true][property.value=/^(innerHTML|outerHTML|insertAdjacentHTML|srcdoc|srcDoc)$/]",
    message: "Never build markup from strings.",
  },
  { selector: "CallExpression[callee.name='eval']", message: "No eval." },
  { selector: "NewExpression[callee.name='Function']", message: "No new Function." },
  { selector: "CallExpression[callee.name='Function']", message: "No Function()." },
  { selector: "CallExpression[callee.property.name='eval']", message: "No window.eval." },
  {
    selector: "MemberExpression[object.name='document'][property.name='write']",
    message: "No document.write.",
  },
];

export default tseslint.config(
  { ignores: ["dist", "playwright-report", "test-results", "coverage"] },
  js.configs.recommended,
  ...tseslint.configs.recommended,
  {
    files: ["**/*.{ts,tsx}"],
    languageOptions: { globals: { ...globals.browser } },
    plugins: { "react-hooks": reactHooks },
    rules: {
      ...reactHooks.configs.recommended.rules,
      "no-restricted-syntax": ["error", ...NO_MARKUP],
    },
  },
  {
    files: ["e2e/**", "scripts/**", "*.config.ts", "*.config.js"],
    languageOptions: { globals: { ...globals.node } },
  },
);
