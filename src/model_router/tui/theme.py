"""Monti TUI theme — Grok-inspired slots, neutral dark + teal accent."""

from __future__ import annotations

# CSS variables consumed by Textual widgets.
MONTI_CSS = """
/* Neutral dark base; one teal accent — not purple-on-white. */
Screen {
    background: #1a1d21;
    color: #e6e8eb;
}

#root {
    layout: horizontal;
    height: 100%;
}

#main-column {
    width: 1fr;
    height: 100%;
    layout: vertical;
}

#transcript {
    height: 1fr;
    border: solid #2c3138;
    padding: 0 1;
    scrollbar-background: #1a1d21;
    scrollbar-color: #4a5560;
}

#composer-row {
    height: auto;
    dock: bottom;
    padding: 0 1 1 1;
}

#slash-menu {
    display: none;
    height: auto;
    max-height: 10;
    background: #14171c;
    border: solid #3d9e8c;
    margin-bottom: 0;
}

#composer {
    border: solid #3d9e8c;
    background: #12151a;
    padding: 0 1;
    height: auto;
    min-height: 3;
    max-height: 8;
}

#composer:focus {
    border: solid #5ec4b0;
}

#right-rail {
    width: 30;
    min-width: 28;
    max-width: 36;
    height: 100%;
    border-left: solid #2c3138;
    background: #14171c;
    padding: 1 1 1 2;
    layout: vertical;
    overflow-y: auto;
}

#rail-title {
    color: #5ec4b0;
    text-style: bold;
    margin-bottom: 0;
}

#rail-cat {
    height: 6;
    width: 22;
    margin-bottom: 1;
}

#rail-mode, #rail-wallet, #rail-quota, #rail-model, #rail-effort, #rail-context, #rail-tasks, #rail-tools {
    margin-bottom: 1;
    height: auto;
}

#rail-mode.rail-plan {
    color: #c9a227;
    text-style: bold;
}

#rail-context, #rail-tasks {
    color: #9aa3ad;
}

#rail-wallet {
    color: #c5cbd3;
}

#rail-model {
    color: #5ec4b0;
    text-style: bold;
}

#rail-effort {
    color: #c5cbd3;
}

#rail-effort.rail-muted {
    color: #7a8490;
}

.rail-label {
    color: #7a8490;
    text-style: bold;
    margin-top: 0;
}

.rail-body {
    color: #c5cbd3;
}

.block {
    margin: 0 0 1 0;
    padding: 0 1;
}

.block-user {
    background: #232a32;
    border-left: thick #5ec4b0;
    color: #f0f3f6;
    text-style: bold;
}

.block-paste {
    background: #2a2430;
    border-left: thick #c9a227;
    color: #f5e6b8;
}

.block-assistant {
    background: #1a1d21;
    border-left: thick #6b8cae;
    color: #e6e8eb;
}

.block-tool {
    background: #16191e;
    border-left: thick #7a8490;
    color: #9aa3ad;
}

.block-tool-name {
    color: #7a8490;
    text-style: bold;
}

.block-error {
    background: #2a1a1a;
    border-left: thick #d46a6a;
    color: #f0c0c0;
}

.block-system {
    color: #7a8490;
}

#status-bar {
    dock: bottom;
    height: 1;
    background: #12151a;
    color: #7a8490;
    padding: 0 1;
}
"""
