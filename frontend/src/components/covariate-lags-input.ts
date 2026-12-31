// Copyright 2026, OpenRemote Inc.
//
// This program is free software: you can redistribute it and/or modify
// it under the terms of the GNU Affero General Public License as
// published by the Free Software Foundation, either version 3 of the
// License, or (at your option) any later version.
//
// This program is distributed in the hope that it will be useful,
// but WITHOUT ANY WARRANTY; without even the implied warranty of
// MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE. See the
// GNU Affero General Public License for more details.
//
// You should have received a copy of the GNU Affero General Public License
// along with this program. If not, see <https://www.gnu.org/licenses/>.
//
// SPDX-License-Identifier: AGPL-3.0-or-later

import { parseCovariateLags } from '../pages/model-configs/covariate-validation';
import { css, html, type PropertyValues } from 'lit';
import { customElement, property, state } from 'lit/decorators.js';
import { OrElement } from '@openremote/or-element';
import '@openremote/or-vaadin-components/or-vaadin-text-field';
import type { OrVaadinTextField } from '@openremote/or-vaadin-components/or-vaadin-text-field';

@customElement('covariate-lags-input')
export class CovariateLagsInput extends OrElement {
    @property() name = '';
    @property() label = 'Regressor lags (steps)';
    @property({ attribute: false }) value: number | number[] | null | undefined;
    @property({ type: Number }) latestPastLag = -1;
    @property() role: 'past' | 'future' = 'future';
    @state() private draft = '';
    @state() private error = '';

    static styles = css`
        :host {
            display: block;
            max-width: 350px;
        }

        or-vaadin-text-field {
            width: 100%;
            min-width: 0;
        }
    `;

    protected willUpdate(changed: PropertyValues) {
        if (changed.has('value') || changed.has('role') || changed.has('latestPastLag')) {
            this.draft = this.value == null ? '' : JSON.stringify(this.value);
            this.error = '';
        }
    }

    checkValidity(): boolean {
        try {
            parseCovariateLags(this.draft, this.role, this.latestPastLag);
            return true;
        } catch {
            return false;
        }
    }

    private onInput(event: Event) {
        this.draft = (event.currentTarget as OrVaadinTextField).value;
        let value: number | number[] | null = null;
        try {
            value = parseCovariateLags(this.draft, this.role, this.latestPastLag);
            this.error = '';
        } catch (error) {
            this.error = (error as Error).message;
        }
        this.requestUpdate();
        this.dispatchEvent(
            new CustomEvent('value-changed', {
                detail: { value, valid: !this.error },
                bubbles: true,
                composed: true
            })
        );
    }

    protected render() {
        return html`<or-vaadin-text-field
            label=${this.label}
            .value=${this.draft}
            helper-text=${this.role === 'past'
                ? `Use steps at or before ${this.latestPastLag}, for example [${this.latestPastLag}]. Counts include -1.`
                : '[0] uses the forecast timestamp; positive steps require later values.'}
            .invalid=${!!this.error}
            .errorMessage=${this.error}
            manual-validation
            @input=${this.onInput}
            required
        ></or-vaadin-text-field>`;
    }
}
