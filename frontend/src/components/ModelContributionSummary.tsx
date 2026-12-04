"use client";

import type { ResearchAttribution } from "@/lib/types";

type Channel = ResearchAttribution["channelScores"][number];

/** Score change below this is treated as "no real effect". */
const MIN_EFFECT = 0.01;
const SHOWN_PER_SIDE = 4;

/**
 * Plain-language view of one SeizureTransformer research attribution.
 *
 * Leads with direction ("raised" / "held down", from electrode occlusion),
 * then timing (from Integrated Gradients), and keeps the raw numbers in a
 * collapsed technical section.
 */
export function ModelContributionSummary({
  attribution,
  onSelectTime,
}: {
  attribution: ResearchAttribution;
  onSelectTime: (seconds: number) => void;
}) {
  const withEffect = attribution.channelScores.filter(
    (channel) => typeof channel.occlusionScoreDrop === "number",
  );
  const raised = withEffect
    .filter((channel) => (channel.occlusionScoreDrop ?? 0) >= MIN_EFFECT)
    .sort((a, b) => (b.occlusionScoreDrop ?? 0) - (a.occlusionScoreDrop ?? 0))
    .slice(0, SHOWN_PER_SIDE);
  const heldDown = withEffect
    .filter((channel) => (channel.occlusionScoreDrop ?? 0) <= -MIN_EFFECT)
    .sort((a, b) => (a.occlusionScoreDrop ?? 0) - (b.occlusionScoreDrop ?? 0))
    .slice(0, SHOWN_PER_SIDE);
  const largest = Math.max(
    ...withEffect.map((channel) => Math.abs(channel.occlusionScoreDrop ?? 0)),
    1e-9,
  );

  const binTotals = attribution.timeBins.map((bin) =>
    bin.channelScores.reduce((sum, value) => sum + Math.abs(value), 0),
  );
  const peakTotal = Math.max(...binTotals, 1e-12);
  const peakBin = attribution.timeBins[binTotals.indexOf(peakTotal)];
  const absolute = (offset: number) => attribution.windowStartSeconds + offset;
  const contextStart = attribution.timeBins[0]?.startSeconds ?? 0;
  const contextEnd =
    attribution.timeBins[attribution.timeBins.length - 1]?.endSeconds ?? 0;

  return (
    <div className="mt-4 rounded-lg border border-rule bg-surface-soft p-4">
      <div className="flex flex-wrap items-baseline gap-x-3 gap-y-1">
        <button
          type="button"
          className="font-semibold underline"
          onClick={() => onSelectTime(attribution.windowStartSeconds)}
        >
          Flagged event {clock(attribution.windowStartSeconds)}–
          {clock(attribution.windowEndSeconds)}
        </button>
        <span className="text-sm text-ink-muted">
          peak score {attribution.score.toFixed(3)}
        </span>
      </div>

      {attribution.crossesModelWindowBoundary ? (
        <p className="mt-2 rounded border border-amber/30 bg-amber-soft px-3 py-2 text-sm text-amber">
          <span aria-hidden="true">⚠ </span>
          This event sits on the edge between two of the model&apos;s 60-second
          windows. Scores there can be artificially high, so check the waveform
          before relying on this flag.
        </p>
      ) : null}

      <p className="mt-3 text-sm">{summarySentence(raised, heldDown)}</p>

      <div className="mt-3 grid gap-4 sm:grid-cols-2">
        <EffectList
          title="Raised the score"
          marker="▲"
          tone="raise"
          channels={raised}
          largest={largest}
          empty="No electrode clearly raised the score."
        />
        <EffectList
          title="Held the score down"
          marker="▼"
          tone="lower"
          channels={heldDown}
          largest={largest}
          empty="No electrode clearly held the score down."
        />
      </div>

      {peakBin ? (
        <div className="mt-4">
          <p className="text-sm">
            <span className="font-semibold">When it mattered most: </span>
            <button
              type="button"
              className="underline"
              onClick={() => onSelectTime(absolute(peakBin.startSeconds))}
            >
              {clock(absolute(peakBin.startSeconds))}–
              {clock(absolute(peakBin.endSeconds))}
            </button>
          </p>
          <div
            className="mt-2 flex overflow-hidden rounded"
            aria-label="Influence over time"
          >
            {attribution.timeBins.map((bin, index) => (
              <button
                type="button"
                key={bin.startSeconds}
                className="h-6 flex-1 bg-teal"
                style={{
                  opacity: 0.12 + (0.88 * binTotals[index]) / peakTotal,
                }}
                aria-label={`Influence at ${clock(absolute(bin.startSeconds))}`}
                title={clock(absolute(bin.startSeconds))}
                onClick={() => onSelectTime(absolute(bin.startSeconds))}
              />
            ))}
          </div>
          <div className="mt-1 flex justify-between text-xs text-ink-muted">
            <span>{clock(absolute(contextStart))}</span>
            <span>darker = more influence · click to view</span>
            <span>{clock(absolute(contextEnd))}</span>
          </div>
        </div>
      ) : null}

      <p className="mt-4 text-xs text-ink-muted">
        How to read this: an electrode &ldquo;raised the score&rdquo; if the
        score falls when that electrode is removed, and &ldquo;held it
        down&rdquo; if the score rises. This shows what the model reacted to,
        not where a seizure starts.
      </p>

      <details className="mt-3 text-xs">
        <summary className="cursor-pointer text-ink-muted">
          Technical details
        </summary>
        <p className="mt-2 text-ink-muted">
          Integrated Gradients (influence) with an electrode-occlusion check
          (score change when the electrode is set to zero). Peak score{" "}
          {attribution.score.toFixed(3)}; threshold{" "}
          {attribution.threshold.toFixed(2)}.
        </p>
        <table className="mt-2 w-full max-w-md text-left">
          <thead>
            <tr className="text-ink-muted">
              <th className="py-1 font-normal">Electrode</th>
              <th className="py-1 font-normal">Influence</th>
              <th className="py-1 font-normal">Score change if removed</th>
            </tr>
          </thead>
          <tbody>
            {[...attribution.channelScores]
              .sort(
                (a, b) => b.meanAbsoluteAttribution - a.meanAbsoluteAttribution,
              )
              .map((channel) => (
                <tr key={channel.label} className="border-t border-rule">
                  <td className="py-1">{channel.label}</td>
                  <td className="py-1">
                    {channel.meanAbsoluteAttribution.toPrecision(3)}
                  </td>
                  <td className="py-1">
                    {channel.occlusionScoreDrop === undefined
                      ? "–"
                      : signed(-channel.occlusionScoreDrop)}
                  </td>
                </tr>
              ))}
          </tbody>
        </table>
      </details>
    </div>
  );
}

function EffectList({
  title,
  marker,
  tone,
  channels,
  largest,
  empty,
}: {
  title: string;
  marker: string;
  tone: "raise" | "lower";
  channels: Channel[];
  largest: number;
  empty: string;
}) {
  const bar = tone === "raise" ? "bg-red" : "bg-teal";
  const text = tone === "raise" ? "text-red" : "text-teal-dark";
  return (
    <div>
      <h3 className={`text-sm font-semibold ${text}`}>
        <span aria-hidden="true">{marker} </span>
        {title}
      </h3>
      {channels.length ? (
        <ul className="mt-2 grid gap-1.5 text-sm">
          {channels.map((channel) => {
            const size = Math.abs(channel.occlusionScoreDrop ?? 0);
            return (
              <li
                key={channel.label}
                className="grid grid-cols-[2.5rem_1fr_4.5rem] items-center gap-2"
              >
                <span className="font-medium">{channel.label}</span>
                <span className="h-2.5 rounded bg-black/10">
                  <span
                    className={`block h-2.5 rounded ${bar}`}
                    style={{ width: `${Math.max(4, (100 * size) / largest)}%` }}
                  />
                </span>
                <span className="text-xs text-ink-muted">
                  {sideOf(channel.label)}
                </span>
              </li>
            );
          })}
        </ul>
      ) : (
        <p className="mt-2 text-sm text-ink-muted">{empty}</p>
      )}
    </div>
  );
}

function summarySentence(raised: Channel[], heldDown: Channel[]): string {
  if (!raised.length && !heldDown.length) {
    return "No single electrode changed the score much on its own.";
  }
  const parts: string[] = [];
  if (raised.length) {
    parts.push(
      `raised mostly by ${names(raised.slice(0, 3))}${sides(raised.slice(0, 3))}`,
    );
  }
  if (heldDown.length) {
    parts.push(
      `held down by ${names(heldDown.slice(0, 3))}${sides(heldDown.slice(0, 3))}`,
    );
  }
  return `In short: the model's score here was ${parts.join(", and ")}.`;
}

function names(channels: Channel[]): string {
  const labels = channels.map((channel) => channel.label);
  if (labels.length <= 1) return labels.join("");
  return `${labels.slice(0, -1).join(", ")} and ${labels[labels.length - 1]}`;
}

function sides(channels: Channel[]): string {
  const unique = new Set(channels.map((channel) => sideOf(channel.label)));
  return unique.size === 1 ? ` (${[...unique][0]} side)` : "";
}

/** 10-20 convention: odd numbers left, even right, "z" midline. */
export function sideOf(label: string): "left" | "right" | "midline" {
  const last = label.slice(-1).toLowerCase();
  if (last === "z") return "midline";
  const digit = Number(last);
  if (Number.isNaN(digit)) return "midline";
  return digit % 2 === 1 ? "left" : "right";
}

function signed(value: number): string {
  return `${value >= 0 ? "+" : "−"}${Math.abs(value).toFixed(3)}`;
}

function clock(seconds: number): string {
  const total = Math.max(0, Math.round(seconds));
  const hours = Math.floor(total / 3600);
  const minutes = Math.floor((total % 3600) / 60);
  const secs = total % 60;
  const mm = String(minutes).padStart(hours ? 2 : 1, "0");
  const ss = String(secs).padStart(2, "0");
  return hours ? `${hours}:${mm}:${ss}` : `${mm}:${ss}`;
}
