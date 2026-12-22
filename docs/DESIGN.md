---
type: "Design System"
title: "FinSavant — Emerald Cyber Design System"
description: "Visual identity, Google Stitch design tokens, component guidelines, and UX conventions for FinSavant."
status: "stable"
version: "1.0"
name: "FinSavant"
colors:
  primary: "#00F59B"
  on-primary: "#040708"
  secondary: "#059669"
  tertiary: "#00E5FF"
  surface: "#080B0D"
  surface-container: "#0F1418"
  surface-container-high: "#161D22"
  surface-container-highest: "#1E272E"
  outline-variant: "#00F59B0F"
  outline-active: "#00F59B3D"
  error: "#EF4444"
typography:
  display-lg:
    fontFamily: "Orbitron, Space Grotesk, sans-serif"
    fontSize: "24px"
    fontWeight: 700
    lineHeight: "32px"
    letterSpacing: "-0.02em"
  body-md:
    fontFamily: "Inter, Roboto, sans-serif"
    fontSize: "14px"
    fontWeight: 400
    lineHeight: "22px"
    letterSpacing: "0px"
rounded:
  sm: "4px"
  md: "8px"
  lg: "12px"
  full: "9999px"
spacing:
  sm: "8px"
  md: "16px"
  lg: "24px"
components:
  kpi-card:
    background: "#161D22"
    borderTopAccent: "#00F59B"
    borderTopAnomaly: "#EF4444"
  chat-starter-chip:
    background: "#080B0D"
    border: "#00F59B0F"
    hoverBorder: "#00F59B"
---

# Design System Document: Emerald Cyber Visual Language

## 1. Overview & Creative Vision: "The Neon Core"

We are using **Emerald Cyber Aesthetics** - a high-tech, high-contrast dark-mode styling system using pure CSS custom properties, obsidian cards, glowing neon borders (`#00F59B0F` default), and glowing cyber-teal charts, completely avoiding flat border strokes or muddy shadows.

The aesthetic balance is strictly high-performance utility: deep dark backgrounds representing cold space, paired with vibrant, high-energy neon emerald representing optimised, active financial flow.

## 2. Colours & Surface Philosophy

### The Palette

The core colour system is built around dark, carbon-rich surfaces punctuated by high-voltage active indicators:
*   `surface` (Base Background): `#080B0D` (deep, pure carbon black)
*   `surface_container` (Mid-ground card base): `#0F1418` (dark obsidian grey)
*   `surface_container_high` (Active/Interactive surface): `#161D22` (medium charcoal)
*   `surface_container_highest` (Tooltip/Popup overlay): `#1E272E`
*   `primary` (Cyber Emerald): `#00F59B` (high-energy, glowing cyber emerald green)
*   `on_primary`: `#040708` (deep black, for text placed on top of emerald)
*   `secondary` (Dark Emerald): `#059669` (for secondary actions and muted states)
*   `tertiary` (Cyber Teal): `#00E5FF` (neon teal, for metrics, data points, and tooltips)
*   `error`: `#EF4444` (neon cherry red, for cost spikes and critical anomalies)

### The "Subtle Glow" Rule

Borders are never pure grey. Boundaries are established using high-contrast surface changes or a semi-transparent glowing outline:
*   **Default borders**: `outline_variant` is `#00F59B0F` (6% opacity emerald green). This creates an extremely subtle, glowing green perimeter that reacts on hover.
*   **Active/Focus borders**: `#00F59B3D` (24% opacity emerald green).
*   **Glassmorphism overlays**: Use `#161D224D` (30% opacity surface) with a `backdrop-filter: blur(16px)` for floating control panels and headers.

## 3. Typography

*   **Display & Headlines**: Orbitron / Space Grotesk style. Wide, technical, high-precision geometry. Fits the aerospace console feel.
*   **Body & Technical Labels**: Inter / Roboto. Extremely readable, clean sans-serif optimized for numbers and multi-column tables.
*   **Typography Weights**:
    *   Technical headers: Bold, tight letter spacing (`-0.02em`).
    *   Numbers / Metrics: Monospace-style alignment, semi-bold `tertiary` (`#00E5FF`) text.

## 4. Components

### 1. Split-Screen Layout

A split-screen canvas layout with a persistent 35% Chat Copilot on the left and a dynamic workspace canvas on the right. This balances natural language conversation with data-rich observability (large tables and charts), enabling the agent to "project" rich UI components to the canvas via the A2UI protocol.

*   **Left Column (Chat)**: Base background `surface` (`#080B0D`). Glassmorphic top bar containing status. Input box anchored at the bottom with a pulsing `#00F59B26` border.
*   **Right Column (Canvas)**: Surface `surface_container` (`#0F1418`). A spacious workspace designed for heavy visual payloads.

### 2. KPI Cards (Emerald Accents)

*   Background: `surface_container_high` (`#161D22`).
*   Accent: Top-border thin neon line in `primary` (`#00F59B`) for positive/optimized metrics or `error` (`#EF4444`) for active anomalies.
*   Value text: Large, glowing font in `#FFFFFF` or `#00E5FF`.

### 3. A2UI Pivot Tables

*   Headers: `surface_container_highest` (`#1E272E`), uppercase lettering, `outline_variant` bottom border.
*   Rows: Alternate background between `surface_container` and `surface_container_high`. No vertical lines.
*   Sorting icons: Neon glowing arrows when active.

### 4. Interactive Charts

*   Grid lines: Very faint `#FFFFFF08`.
*   Data curves: Neon glowing paths in `primary` (`#00F59B`) and `tertiary` (`#00E5FF`) with vertical glow gradients below.

### 5. Telemetry Syncing Loader Overlay

A glassmorphic vertical scanning _visual sync overlay_ triggers automatically when the JSON A2UI payload is streaming. This solves the UX "frozen visual state" by clearly indicating to the user that the canvas data is actively synchronising.

*   **Trigger**: Active during SSE streaming of telemetry payloads (detected when `isStreaming` is `true` and JSON block starts).
*   **Aesthetics**: Glassmorphic absolute-positioned container over the right column canvas (`background-color: rgba(8, 11, 13, 0.75)` with `backdrop-filter: blur(3px)`).
*   **Visual Elements**:
    *   Outer Spinning Ring: Glowing cyber emerald border (`3px solid rgba(0, 245, 155, 0.05)` with `borderTopColor: var(--color-primary)`) animating inline.
    *   Inner Pulsing Core: Glow-pulsed circular green dot (`box-shadow: 0 0 10px rgba(0, 245, 155, 0.4)`).
    *   Vertical Scanning Beam: Glowing linear gradient neon laser scanning downwards continuously (`animation: scan-vertical 3s linear infinite`).

### 6. Chat Starter Chips

*   **Aesthetics**: Glassmorphic dark card in the chat input sidebar (`background: var(--color-surface)` with `border: var(--border-glow-default)`).
*   **Interactivity**: Moves on hover with a smooth transition (`transition: var(--transition-fast)`), brightening boundaries to `var(--color-primary)` and applying a glowing neon background glow (`rgba(0, 245, 155, 0.04)`).
*   **Disabled State (Loading Guard)**: Opacity is restricted to `0.5` with a locked pointer indicator (`cursor: not-allowed`). All active hover scaling and background glow animations are completely suppressed to provide intuitive visual gating.

### 7. Expandable Chat Panel, Markdown Copy & Deep-Link Prefill

*   **Expand / Collapse Toggle**: An icon button in the chat header (`Maximize2` / `Minimize2`) toggles `.app-shell.chat-expanded`, widening the chat panel smoothly to `min(920px, 68vw)` on desktop (full-width below `1100px`) and collapsing on `Escape`.
*   **Copy Chat as Markdown**: A header button (`Copy` / `Check`) formats the conversation via `formatChatAsMarkdown()` (stripping fenced `json+a2ui` blocks for readability) and copies it to the clipboard with a hidden `<textarea>` fallback and 2-second confirmation icon.
*   **Deep-Link Prompt Prefill**: Reading `?prompt=...` on mount pre-fills the chat composer input and removes the query parameter from browser history without auto-sending, supporting 1-click links from hourly fast-burn alert digests.

### 8. Forensic Investigation Canvas (`forensics` A2UI), Gross/Net Toggle & Drill-Downs

*   **Gross / Net Segmented Toggle**: Header pill control (`Gross` | `Net`) refetches `/api/dashboard?costBasis=gross|net`, dims the dashboard subtly during refresh, labels the MTD card with active basis, and surfaces the net-after-credits amount when credits are non-zero.
*   **AI Share & Serverless Share KPI Cards**: A responsive 5-card KPI row (`repeat(auto-fit, minmax(150px, 1fr))`) surfaces dedicated **AI Share** (`%`, MTD spend, plus latest DoD/MoM **Top mover overall** delta) and **Serverless Share** (`%`, MTD spend for Cloud Run, Functions, App Engine & Pub/Sub) cards, each with its own 1-click 7-day drill-down prompt.
*   **1-Click Drill-Downs**: Every day on the daily cost SVG chart has a clickable hit-target launching historical spike forensics for that UTC date, and every row in the Cost Explorer table highlights with an `Investigate →` hint to trigger SKU/hourly/telemetry drill-down.
*   **`ForensicsPanel` Component**: Dedicated obsidian-card view rendering domain/basis/date badges, an hourly UTC spike bar chart (peak hour in coral `#EF4444`), a SKU & unit delta table, status-coded telemetry evidence cards, a copyable `gcloud` guardrail command, and 1-click **Audit Guardrails** / **Recommendations** action buttons.
*   **Brand Identity & Fresh Delivery**: Custom emerald/teal waveform-and-sparkle favicon (`frontend/public/favicon.svg`) and `Cache-Control: no-cache, no-store, must-revalidate` on `index.html` responses.

