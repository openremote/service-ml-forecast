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

export function parseCovariateLags(text: string, role: 'past' | 'future', latestPastLag = -1): number | number[] {
    const value: unknown = JSON.parse(text);
    if (role === 'past' && Number.isInteger(value) && (value as number) > 0 && latestPastLag === -1) return value as number;
    if (
        Array.isArray(value) &&
        value.length > 0 &&
        value.every((v) => typeof v === 'number' && Number.isInteger(v) && (role === 'past' ? v <= latestPastLag : v >= 0))
    ) {
        return value as number[];
    }
    throw new Error(
        role === 'past'
            ? `Use negative steps at or before ${latestPastLag}, for example [${latestPastLag}]. Counts include -1 and require a forecast within one output chunk.`
            : 'Use a list of zero or positive steps, such as [0] or [0, 1].'
    );
}
