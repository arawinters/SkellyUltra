// The jaw settings (style and sensitivity) of a file, shared by the add and
// edit dialogs: how the mouth movement sent with the file is built.

import { css, html } from "lit";
import { live } from "lit/directives/live.js";
import type { JawInfo, JawSettings } from "../api/types";
import { strings } from "../strings";

// The style whose sensitivity does nothing
const APP_STYLE = "app";

export const defaultJaw = (info: JawInfo): JawSettings => ({
	style: info.default_style,
	sensitivity: info.default_sensitivity,
});

export const sameJaw = (a: JawSettings, b: JawSettings): boolean =>
	a.style === b.style && a.sensitivity === b.sensitivity;

export const jawStyleName = (style: string): string =>
	strings.jawStyleNames[style] ?? style;

// What HA last sent for a file, for a note under the settings
export function jawLastSent(jaw: JawSettings | null): string {
	if (!jaw) {
		return strings.jawNone;
	}
	return jaw.style === APP_STYLE
		? strings.jawLastApp
		: strings.jawLast(jawStyleName(jaw.style), jaw.sensitivity);
}

// The default style first, then the others in the backend's order
const orderedStyles = (info: JawInfo): string[] => [
	info.default_style,
	...info.styles.filter((s) => s !== info.default_style),
];

// The style select and sensitivity slider. idPrefix keeps ids unique within
// a dialog; onChange gets the whole new settings.
export function renderJawFields(
	info: JawInfo,
	value: JawSettings,
	disabled: boolean,
	onChange: (value: JawSettings) => void,
	idPrefix = "jaw",
) {
	const sensitivityApplies = value.style !== APP_STYLE;
	return html`
		<div class="jaw-field">
			<label for="${idPrefix}-style">${strings.jawStyle}</label>
			<select
				id="${idPrefix}-style"
				class="jaw-style"
				.value=${live(value.style)}
				?disabled=${disabled}
				@change=${(ev: Event) =>
					onChange({
						...value,
						style: (ev.target as HTMLSelectElement).value,
					})}
			>
				${orderedStyles(info).map(
					// ?selected sets the first render (the select's value binding
					// runs before its options exist); .value keeps later renders right
					(
						style,
					) => html`<option value=${style} ?selected=${style === value.style}>
						${jawStyleName(style)}
					</option>`,
				)}
			</select>
		</div>
		<div class="jaw-field">
			<label for="${idPrefix}-sensitivity">${strings.jawSensitivity}</label>
			<span class="jaw-range">
				<span class="jaw-end">${strings.jawFewer}</span>
				<input
					id="${idPrefix}-sensitivity"
					class="jaw-sensitivity"
					type="range"
					min=${info.min_sensitivity}
					max=${info.max_sensitivity}
					step="1"
					title=${strings.jawSensitivityTitle(value.sensitivity)}
					.value=${live(String(value.sensitivity))}
					?disabled=${disabled || !sensitivityApplies}
					@input=${(ev: Event) =>
						onChange({
							...value,
							sensitivity: Number((ev.target as HTMLInputElement).value),
						})}
				/>
				<span class="jaw-end">${strings.jawMore}</span>
				<output class="jaw-value" for="${idPrefix}-sensitivity">
					${value.sensitivity}
				</output>
			</span>
		</div>
		<p class="jaw-hint">
			${sensitivityApplies ? strings.jawSyllablesHint : strings.jawAppHint}
		</p>
	`;
}

export const jawStyles = css`
	.jaw-field {
		display: grid;
		grid-template-columns: 110px 1fr;
		align-items: center;
		gap: 8px;
		margin-top: 8px;
	}

	@media (max-width: 600px) {
		.jaw-field {
			grid-template-columns: 1fr;
			gap: 4px;
		}
	}

	.jaw-field select {
		justify-self: start;
		font: inherit;
		padding: 4px 8px;
		color: var(--primary-text-color);
		background: var(--card-background-color, #fff);
		border: 1px solid var(--divider-color);
		border-radius: 4px;
	}

	.jaw-range {
		display: flex;
		align-items: center;
		gap: 8px;
	}

	.jaw-range input[type="range"] {
		flex: 1;
		min-width: 120px;
		accent-color: var(--primary-color);
	}

	.jaw-end {
		font-size: 12px;
		color: var(--secondary-text-color);
	}

	.jaw-value {
		min-width: 1.5em;
		text-align: right;
		font-variant-numeric: tabular-nums;
	}

	.jaw-hint {
		margin: 8px 0 0;
		font-size: 12px;
		color: var(--secondary-text-color);
	}
`;
