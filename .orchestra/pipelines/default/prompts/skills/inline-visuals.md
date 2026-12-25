---
name: inline-visuals
description: "Pure-JSON Apache ECharts recipes and KaTeX math guidance for inline dashboard visuals. Use when emitting chart/echarts fences: boxplot, capped CI whiskers, Q-Q, residuals, dual-axis dataZoom, heatmap, or grouped bar."
---

# Inline Dashboard Visuals (ECharts + KaTeX)

Use this skill for interactive charts and explanatory math rendered inline inside the web dashboard. For Telegram phone requests (`[HH:MM TG]`), keep using `tg-metrics-charts` PNG cards via `send_file` / `send_files`; inline chart fences collapse to their `title` and `desc` summary in Telegram.

## Fence & Sanitizer Contract

- Emit a top-level standalone ```` ```chart ```` (or ```` ```echarts ````) fence with header attributes `title="..." desc="..."` and optional `height=340` (default `340`, clamped `80..1200`).
- Put a concise finding in `desc`; both the dashboard card header and Telegram summary read `title` and `desc` from fence metadata.
- Body must be strict standard Apache ECharts JSON (parseable by `JSON.parse`):
  - No JavaScript functions, callbacks, or expressions (`renderItem`, `formatter`, `color` functions).
  - The renderer strips all `formatter` fields, `toolbox`, `graphic`, and external URLs (`link`, `sublink`, image URLs) and enforces `tooltip.renderMode = "richText"`.
  - Omit hard-coded background, axis, and text theme colors so light and dark dashboard themes apply automatically.
  - Keep specs under `256 KiB` and `10,000` total points (including generated points).
  - For Cartesian charts, set `grid: { "containLabel": true }`, reserve at least `top: 68` with `legend: { "type": "scroll", "top": 4 }` whenever a top legend pairs with `yAxis.name` (avoiding 390 px mobile overlap), and reserve `bottom: 58` (or `76` for a horizontal `visualMap`) for bottom controls.
  - Set `nameLocation: "middle"` on `xAxis`, `nameTextStyle: { "align": "left" }` on left `yAxis` (`"right"` on a second `yAxis`), and `label: { "position": "insideEndTop" }` on diagonal `markLine`s so labels never clip.
  - Compute inferential statistics (`F`, `p`, Shapiro-Wilk, Tukey HSD, quantiles, residuals) in Python first. Never invent measurements; label synthetic or illustrative examples explicitly.

## Explanatory KaTeX Math

- Inline math: `$x_i$` (no spaces immediately inside `$`) or `\(x_i\)` (prefer `\(...\)` when punctuation or currency makes `$` ambiguous).
- Display equations: `$$...$$` (single-line or multiline) outside raw HTML and code blocks/spans.
- Escaping: write `\$` for literal dollar signs when needed; plain currency amounts such as `$5` and `$10` stay literal text.
- Self-contained only: `trust: false`, bounded macro expansion per expression, no shared macros across expressions, and no `\[...\]` delimiter.

## Pure-JSON ECharts Recipes (All Example Data Below Are Synthetic)

### 1. Native Transform Boxplot (Raw Groups + Outliers)

Use ECharts' built-in `dataset.transform` (`type: "boxplot"`) with numeric `datasetIndex` (`1` for boxes, `2` for `fromTransformResult: 1` outliers). Omit `xAxis.data` because the native transform emits string indices `"0"`, `"1"`, `"2"` without a formatter; name groups in `xAxis.name` or `desc`.

```chart title="Group latency distribution (synthetic)" desc="Synthetic illustrative data: Group 2 shows wider spread and one upper outlier." height=340
{
  "dataset": [
    {
      "source": [
        [42, 46, 48, 51, 53, 55, 58, 61, 64, 49, 52, 54],
        [48, 52, 56, 59, 62, 65, 68, 72, 75, 58, 61, 63],
        [54, 60, 66, 70, 74, 79, 83, 88, 92, 68, 73, 128]
      ]
    },
    {
      "transform": { "type": "boxplot" }
    },
    {
      "fromDatasetIndex": 1,
      "fromTransformResult": 1
    }
  ],
  "tooltip": { "trigger": "item" },
  "legend": { "type": "scroll", "top": 4 },
  "grid": { "containLabel": true, "top": 68, "left": 20, "right": 20, "bottom": 38 },
  "xAxis": {
    "type": "category",
    "name": "Group (0 = A, 1 = B, 2 = C)",
    "nameLocation": "middle",
    "nameGap": 26
  },
  "yAxis": {
    "type": "value",
    "name": "Latency (ms, synthetic)",
    "nameTextStyle": { "align": "left" }
  },
  "series": [
    { "name": "Distribution", "type": "boxplot", "datasetIndex": 1 },
    { "name": "Outlier", "type": "scatter", "datasetIndex": 2 }
  ]
}
```

### 2. Capped CI Whiskers / Forest Plot (Tukey HSD or A/B Intervals)

ECharts has no native error-bar series and `custom.renderItem` requires JS. Use a collapsed native `boxplot` tuple `[ci_low, ci_low, estimate, ci_high, ci_high]` with `boxWidth: [2, 2]` and `orient: "horizontal"`, overlaid with a `scatter` point estimate and a vertical `markLine` at `xAxis: 0`.

```chart title="Pairwise contrast intervals (synthetic)" desc="Synthetic illustrative intervals: B minus A lies above zero; C minus B lies below zero." height=320
{
  "tooltip": { "trigger": "item" },
  "legend": { "top": 6 },
  "grid": { "containLabel": true, "top": 48, "left": 16, "right": 24, "bottom": 38 },
  "xAxis": {
    "type": "value",
    "name": "Effect delta (synthetic)",
    "nameLocation": "middle",
    "nameGap": 26
  },
  "yAxis": {
    "type": "category",
    "data": ["Variant C - B", "Variant C - A", "Variant B - A"]
  },
  "series": [
    {
      "name": "Confidence interval",
      "type": "boxplot",
      "orient": "horizontal",
      "boxWidth": [2, 2],
      "data": [
        [-2.4, -2.4, -1.3, -0.2, -0.2],
        [-0.4, -0.4, 0.8, 2.0, 2.0],
        [0.9, 0.9, 2.1, 3.3, 3.3]
      ]
    },
    {
      "name": "Point estimate",
      "type": "scatter",
      "symbolSize": 9,
      "data": [
        [-1.3, "Variant C - B"],
        [0.8, "Variant C - A"],
        [2.1, "Variant B - A"]
      ],
      "markLine": {
        "silent": true,
        "symbol": ["none", "none"],
        "label": { "position": "insideEndTop" },
        "lineStyle": { "type": "dashed" },
        "data": [{ "xAxis": 0, "name": "Zero" }]
      }
    }
  ]
}
```

### 3. Normal Q-Q Plot (Scatter + 45-Degree Reference `markLine`)

Compute theoretical normal quantiles and standardized observed quantiles in Python (`scipy.stats.probplot`), set explicit symmetric `min`/`max` covering the diagonal `markLine` endpoints, and disable `axisLine.onZero` so axes stay on the perimeter.

```chart title="Residual Q-Q diagnostic (synthetic)" desc="Synthetic illustrative quantiles closely track the y = x reference line." height=340
{
  "tooltip": { "trigger": "item" },
  "legend": { "type": "scroll", "top": 4 },
  "grid": { "containLabel": true, "top": 68, "left": 20, "right": 24, "bottom": 38 },
  "xAxis": {
    "type": "value",
    "name": "Theoretical z",
    "nameLocation": "middle",
    "nameGap": 26,
    "min": -2.2,
    "max": 2.2,
    "axisLine": { "onZero": false }
  },
  "yAxis": {
    "type": "value",
    "name": "Observed z (synthetic)",
    "nameTextStyle": { "align": "left" },
    "min": -2.2,
    "max": 2.2,
    "axisLine": { "onZero": false }
  },
  "series": [
    {
      "name": "Quantiles",
      "type": "scatter",
      "symbolSize": 7,
      "data": [
        [-1.96, -2.04], [-1.53, -1.49], [-1.22, -1.25], [-0.97, -0.92],
        [-0.74, -0.77], [-0.52, -0.49], [-0.32, -0.35], [-0.12, -0.09],
        [0.08, 0.06], [0.28, 0.31], [0.49, 0.46], [0.71, 0.74],
        [0.95, 0.98], [1.22, 1.19], [1.53, 1.60], [1.96, 2.07]
      ],
      "markLine": {
        "silent": true,
        "symbol": ["none", "none"],
        "label": { "position": "insideEndTop" },
        "lineStyle": { "type": "dashed", "width": 1.5 },
        "data": [
          [
            { "coord": [-2.1, -2.1], "name": "y = x" },
            { "coord": [2.1, 2.1] }
          ]
        ]
      }
    }
  ]
}
```

### 4. Residual Plot with ±2σ Band (`markArea` + `markLine`)

Split in-band and flagged residuals into two `scatter` series so the legend distinguishes outliers cleanly without JS point formatters.

```chart title="Standardized residuals vs fitted (synthetic)" desc="Synthetic illustrative residuals: most points lie inside ±2σ with two flagged points." height=340
{
  "tooltip": { "trigger": "item" },
  "legend": { "type": "scroll", "top": 4 },
  "grid": { "containLabel": true, "top": 68, "left": 20, "right": 36, "bottom": 38 },
  "xAxis": {
    "type": "value",
    "name": "Fitted value (synthetic)",
    "nameLocation": "middle",
    "nameGap": 26,
    "scale": true,
    "axisLine": { "onZero": false }
  },
  "yAxis": {
    "type": "value",
    "name": "Standardized residual",
    "nameTextStyle": { "align": "left" },
    "min": -3.2,
    "max": 3.2
  },
  "series": [
    {
      "name": "Within ±2σ",
      "type": "scatter",
      "symbolSize": 7,
      "data": [
        [10.2, -0.6], [12.5, 0.4], [14.1, -1.1], [16.0, 0.8], [18.3, -0.3],
        [20.4, 1.3], [22.1, -0.9], [24.8, 0.2], [26.5, 1.5], [28.0, -1.4],
        [30.2, 0.5], [32.4, -0.7], [34.1, 1.1], [36.8, -0.2]
      ],
      "markArea": {
        "silent": true,
        "itemStyle": { "opacity": 0.12 },
        "data": [[{ "name": "±2σ band", "yAxis": -2 }, { "yAxis": 2 }]]
      },
      "markLine": {
        "silent": true,
        "symbol": ["none", "none"],
        "lineStyle": { "type": "dashed" },
        "data": [{ "yAxis": 0 }, { "yAxis": 2 }, { "yAxis": -2 }]
      }
    },
    {
      "name": "Flagged |r| > 2",
      "type": "scatter",
      "symbolSize": 9,
      "data": [[19.2, 2.55], [33.0, -2.42]]
    }
  ]
}
```

### 5. Dual-Axis Time Series with `dataZoom`

Pair a volume `bar` (`yAxisIndex: 0`) with a rate `line` (`yAxisIndex: 1`), `tooltip.trigger: "axis"`, and both `inside` and `slider` `dataZoom` (the renderer automatically disables `inside` zoom on mobile outside fullscreen).

```chart title="Daily volume and conversion index (synthetic)" desc="Synthetic illustrative series: volume and index climb together across 12 days." height=360
{
  "tooltip": { "trigger": "axis" },
  "legend": { "type": "scroll", "top": 4 },
  "grid": { "containLabel": true, "top": 68, "left": 20, "right": 20, "bottom": 64 },
  "xAxis": {
    "type": "category",
    "data": ["D1", "D2", "D3", "D4", "D5", "D6", "D7", "D8", "D9", "D10", "D11", "D12"]
  },
  "yAxis": [
    {
      "type": "value",
      "name": "Sessions (synthetic)",
      "nameTextStyle": { "align": "left" }
    },
    {
      "type": "value",
      "name": "Index (synthetic)",
      "nameTextStyle": { "align": "right" },
      "min": 0,
      "max": 20
    }
  ],
  "dataZoom": [
    { "type": "inside" },
    { "type": "slider", "height": 22, "bottom": 10 }
  ],
  "series": [
    {
      "name": "Sessions",
      "type": "bar",
      "yAxisIndex": 0,
      "barMaxWidth": 24,
      "data": [120, 138, 145, 132, 160, 178, 172, 190, 205, 198, 218, 230]
    },
    {
      "name": "Index",
      "type": "line",
      "yAxisIndex": 1,
      "smooth": true,
      "data": [9.2, 9.8, 10.4, 10.1, 11.5, 12.2, 11.9, 13.0, 13.8, 13.4, 14.5, 15.1]
    }
  ]
}
```

### 6. Heatmap (Matrix / Correlation Grid with `visualMap`)

Use `[colIndex, rowIndex, value]` triples with `label: { "show": true }` and a bottom horizontal `visualMap` (`grid.bottom >= 76` so axis labels stay clear of the colorbar).

```chart title="Feature correlation matrix (synthetic)" desc="Synthetic illustrative correlations: Speed and Score covary positively; Errors inversely." height=360
{
  "tooltip": { "trigger": "item" },
  "grid": { "containLabel": true, "top": 18, "left": 16, "right": 20, "bottom": 78 },
  "xAxis": {
    "type": "category",
    "data": ["Speed", "Memory", "Errors", "Score"],
    "splitArea": { "show": true }
  },
  "yAxis": {
    "type": "category",
    "data": ["Speed", "Memory", "Errors", "Score"],
    "splitArea": { "show": true }
  },
  "visualMap": {
    "min": -1,
    "max": 1,
    "calculable": true,
    "orient": "horizontal",
    "left": "center",
    "bottom": 6
  },
  "series": [
    {
      "name": "Correlation",
      "type": "heatmap",
      "label": { "show": true },
      "data": [
        [0, 0, 1.0], [1, 0, 0.35], [2, 0, -0.58], [3, 0, 0.72],
        [0, 1, 0.35], [1, 1, 1.0], [2, 1, -0.18], [3, 1, 0.24],
        [0, 2, -0.58], [1, 2, -0.18], [2, 2, 1.0], [3, 2, -0.81],
        [0, 3, 0.72], [1, 3, 0.24], [2, 3, -0.81], [3, 3, 1.0]
      ]
    }
  ]
}
```

### 7. Grouped Bar Comparison

Use `tooltip.trigger: "axis"` with `axisPointer.type: "shadow"`, `barMaxWidth`, and top direct labels.

```chart title="Baseline vs treatment by segment (synthetic)" desc="Synthetic illustrative scores: Treatment exceeds Baseline in all four segments." height=340
{
  "tooltip": { "trigger": "axis", "axisPointer": { "type": "shadow" } },
  "legend": { "type": "scroll", "top": 4 },
  "grid": { "containLabel": true, "top": 68, "left": 20, "right": 20, "bottom": 20 },
  "xAxis": {
    "type": "category",
    "data": ["Segment A", "Segment B", "Segment C", "Segment D"]
  },
  "yAxis": {
    "type": "value",
    "name": "Score (synthetic)",
    "nameTextStyle": { "align": "left" }
  },
  "series": [
    {
      "name": "Baseline",
      "type": "bar",
      "barMaxWidth": 26,
      "label": { "show": true, "position": "top" },
      "data": [62, 71, 58, 66]
    },
    {
      "name": "Treatment",
      "type": "bar",
      "barMaxWidth": 26,
      "label": { "show": true, "position": "top" },
      "data": [69, 76, 65, 74]
    }
  ]
}
```

## Gotchas

- **No JS `renderItem` for error bars:** LLMs often emit `type: "custom"` with a JS `renderItem` function for Tukey HSD / A/B CI plots; strict JSON rejects it. Always use Recipe 2 (`boxplot` `[low, low, estimate, high, high]` + `boxWidth: [2, 2]` + `orient: "horizontal"` + `scatter` + `markLine` at `xAxis: 0`).
- **Native boxplot transform category keys:** ECharts' `dataset.transform: { "type": "boxplot" }` emits string keys `"0"`, `"1"`, `"2"` without `itemNameFormatter` (which is stripped with formatters). Omit `xAxis.data` and label groups in `xAxis.name` or `desc` — passing custom strings in `xAxis.data` mismatches `"0"` and draws empty boxes.
- **Q-Q `markLine` bounds and zero-crossing axes:** Ensure `xAxis`/`yAxis` `min`/`max` contain both `coord` endpoints (otherwise ECharts drops the diagonal line) and set `axisLine: { "onZero": false }` so axes stay on the perimeter instead of crossing the legend.
- **No `formatter`, `toolbox`, `graphic`, or URLs:** All formatter properties, `toolbox`, `graphic`, and URLs are stripped by the sanitizer.
- **No nested fences:** Emit ```` ```chart ```` / ```` ```echarts ```` only as top-level standalone fences (not inside blockquotes or list items) with `title` and `desc` in the fence header.
- **No spaces inside `$ ... $`:** Inline KaTeX requires tight `$x_i$` delimiters (prefer `\(x_i\)` when ambiguous) and does not use `\[...\]`.
- **Keep Telegram PNGs separate:** Do not replace `tg-metrics-charts` PNG cards with inline chart fences when replying to `[HH:MM TG]` phone requests.
