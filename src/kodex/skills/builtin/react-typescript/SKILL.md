---
name: react-typescript
description: Conventions for React + TypeScript front ends
languages: [TypeScript, JavaScript]
manifests: [Node.js, TypeScript]
keywords: [react, tsx, jsx, vite, nextjs, next.js, typescript]
---
- Check package.json for the framework (Vite, Next.js, CRA), the test runner (Vitest, Jest, Playwright) and the package manager lockfile (npm, pnpm, yarn). Use the same tools; do not switch package managers.
- Keep `strict` TypeScript happy: no `any` unless the surrounding code already uses it; type props and API responses explicitly.
- Function components and hooks only. Follow the rules of hooks; keep effects minimal and give them complete dependency arrays. Derive values instead of duplicating state.
- Reuse existing components, styles and utilities before writing new ones. Match the styling approach in use (CSS modules, Tailwind, plain CSS).
- Accessibility: real buttons/links for actions, labels for inputs, keyboard support for custom widgets, `alt` text for images.
- Never render untrusted HTML with `dangerouslySetInnerHTML`.
- Validate with the project's own scripts (`npm run build` / `tsc --noEmit`, `npm test`), running the narrowest test first.
