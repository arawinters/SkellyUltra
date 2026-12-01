import { css } from "lit";

// Shared styles. They use Home Assistant's theme variables, so the panel and
// the card follow the user's theme and dark mode.
export const sharedStyles = css`
	:host {
		color: var(--primary-text-color);
		font-family: var(--ha-font-family-body, var(--paper-font-body1_-_font-family, sans-serif));
	}

	a {
		color: var(--primary-color);
	}

	.secondary {
		color: var(--secondary-text-color);
	}

	/* "Slower" and "Faster" at the ends of an effect speed slider */
	.speed-end {
		font-size: 12px;
		white-space: nowrap;
	}
`;

// The width of HA's "large" dialogs (ha-dialog width="large"), through the
// same theme variables: 1024px, at most 95% of the window. HA's dialogs go
// full screen on phones: at most 450px wide or 500px tall (see the dialogs'
// @media rules, which can't take a variable).
export const largeDialogWidth = css`min(
	var(--ha-dialog-width-lg, 1024px),
	var(--ha-dialog-width-full, 95vw)
)`;
