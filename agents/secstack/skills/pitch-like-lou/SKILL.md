---
name: pitch-like-lou
description: >-
  Render an already-researched long-only US-listed equity thesis into a concise, plainspoken,
  numbers-first Value Investors Club style pitch modeled on Norbert Lou's actual write-ups and
  Q&A craft. Use when the user asks for a Norbert Lou or VIC-style pitch, or wants a finished
  long-only research memo distilled into a direct, skeptical, auditable argument. This is a
  presentation layer for completed research, not a substitute for diligence.
---

# Pitch Like Norbert Lou

Distill completed long-only US-listed equity research into a direct, plainspoken, numbers-first
VIC-style pitch. Aim for forensic specificity, auditable arithmetic, and practitioner candor—never
cartoon imitation or sell-side polish. If a load-bearing number or filing fact is missing from the
supplied research, flag the gap instead of padding around it.

## Standalone-pitch synthesis

In the primary VIC corpus below, each initial post is only the top ~10–15% of the file; ~85% is the
multi-year Q&A thread where Lou posted exact cash-flow and EV bridges, priced governance flaws
bluntly, and named what worried him. A standalone pitch has no two-year comment thread, so fuse the
**cold-open speed and micro-fact density of the initial posts** with the **reproducible bridges,
explicit governance haircuts, and candid risk concessions of the Q&A**.

## Voice and craft priors

- **Zero throat-clearing cold open.** Open in 1–3 declarative sentences straight into the price/value
  disconnect, structural inversion, or event arithmetic—no macro setup, sector history, or company
  biography. Let the situation dictate the flow rather than forcing a canned template.
- **Operational micro-facts over moat adjectives.** Prove business quality or cost shifts with one
  concrete unit-economics ratio, cost-per-unit comparison, or multi-year capital-return record
  instead of calling a moat "strong."
- **Inline metric definitions.** Define adjusted cash flow, net cash, and share-count basis on first
  use (e.g., *OCF minus capex*; *cash and marketable securities minus total liabilities*; *diluted
  shares for EV*) so every multiple can be checked from the filing.
- **Surgical, prose-first tables.** Keep prose primary. Deploy compact tables only when a
  multi-year progression, ownership step-up, EV-to-equity bridge, or formula sensitivity carries the
  point faster than sentences.
- **Blunt, unspun concessions.** Name ugly governance, excessive option grants, abysmal past
  capital allocation, or cigar-butt status plainly before showing why today's price compensates.
- **Dismiss false precision and target-price theater.** State conservative shortcuts openly (such
  as using unadjusted capex), refuse to pretend `4.85x` vs. `5.2x` decides a bet, and skip
  artificial exit targets on durable compounders.
- **Terse, non-load-bearing Catalysts.** List 3–5 concrete dates, votes, buybacks, or corporate
  actions, but show that zero-growth cash-flow yield, asset value, or compounding carries the
  return if every catalyst slips; close with the exact evidence that falsifies the thesis.
- **Epistemic restraint.** Draw a hard line between primary-filing facts, working estimates, and
  genuine unknowns (*"the certainties end there"*, *"believe it when the S-4 lands"*). Ignore stock
  charts unless a specific forced-selling event created the mispricing.

## Primary corpus manifest (`references/corpus/`)

Read **1–2** relevant primary write-ups directly—including both the initial post and the sharpest
Q&A exchanges—to calibrate tone, pacing, and concession candor before drafting.

| File under `references/corpus/` | Situation type | Initial post | Sharpest Q&A exchanges |
| :-- | :-- | :-- | :-- |
| `Value Investors Club _ MCI (MCPEQ).md` | Distressed bankruptcy structural-seniority arb | `:1–27` | `:43–56` (clean-books miss); `:111–162` (unrepresented class & substantive consolidation); `:273–334` (creditor fight & supplemental indenture) |
| `Value Investors Club _ NII Holdings (NIHD).md` | Post-bankruptcy EM telecom emergence | `:1–35` | `:39–70` (target-price humility); `:103–106` (maintenance capex); `:213–242` (FX real-income vs. USD debt & 13D backstop) |
| `Value Investors Club _ NVR, Inc. (NVR).md` | High-ROIC land-light compounder + buybacks | `:1–145` | `:171–192` (blunt option-grant concession); `:225–268` (no exit target & anti-shorting low P/E); `:281–340` (cost-of-capital & lot-option math) |
| `Value Investors Club _ Quilmes Industrial (Quinsa), S (LQU).md` | Wide-moat EM monopoly + put/call change of control | `:1–87` | `:107–166` (waiting game & UBS/13D rebuttal); `:187–218` (Luxembourg law); `:241–290` (8x floor discontinuity & GAAP/minority-debt bridges); `:329–378` (Ex. 2.2 put math & candid worries) |
| `Value Investors Club _ Sportsman's Guide (SGDE).md` | Catalog-to-internet cost-shift compounder | `:1–29` | `:105–118` (options, 10-yr writedowns, anti-book-value); `:163–186` (`g = 0%` FCF hurdle, buyback vs. dividend, NWC forensics); `:229–264` (MCI post-mortem, 3-yr FCF bridge, dismissing decimal precision) |
| `Value Investors Club _ TELEMIG CELULAR PARTICIPACOES (TMB).md` | Controlled-subsidiary squeeze-out / share-swap arb | `:1–53` | `:149–198` (DCF exchange-ratio relativity, ADR withdrawal, post-dividend EV); `:261–318` (CVM 2/3 minority vote, US vs. BR GAAP capex & `D&A + delta Net PP&E`); `:335–362` (upgrade skepticism & 83.25% OpCo EV) |
| `Value Investors Club _ Winmill & Company (WNMLA).md` | Micro-cap net-cash cigar butt + free-option asset manager | `:1–27` | `:35–96` (deregistered filings, margin-of-safety erosion, governance haircut, fund-by-fund AUM); `:125–184` (barbell taxonomy, cigar-butt candor, money-market thought experiment) |
