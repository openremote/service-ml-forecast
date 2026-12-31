const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const { test } = require('node:test');
const ts = require('typescript');

function sourceExports(relative, dependencies = {}, document = undefined, window = undefined) {
    const source = fs.readFileSync(path.join(__dirname, '..', 'src', relative), 'utf8');
    const { outputText } = ts.transpileModule(source, {
        compilerOptions: { module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2022 }
    });
    const exported = {};
    new Function('exports', 'require', 'document', 'window', outputText)(exported, (name) => dependencies[name] ?? {}, document, window);
    return exported;
}

const { weaValidationMessage } = sourceExports('pages/model-configs/wea-validation.ts');
const { responseError } = sourceExports('services/api-errors.ts');
const base = { past_period: 'P7D', past_count: 4, forecast_frequency: '1h', forecast_periods: 24 };

for (const [name, settings] of [
    ['weekly default', {}],
    ['exact weekly horizon', { forecast_periods: 168 }],
    ['equivalent hours', { past_period: 'PT168H', forecast_periods: 168 }],
    ['equivalent weeks', { past_period: 'P1W', forecast_periods: 168 }],
    ['combined elapsed duration', { past_period: 'P6DT24H', forecast_periods: 168 }],
    ['half-hourly boundary', { forecast_frequency: '30min', forecast_periods: 336 }],
    ['two-hourly boundary', { forecast_frequency: '2h', forecast_periods: 84 }],
    ['one historical period', { past_count: 1 }],
    ['maximum historical periods', { past_count: 100 }],
    ['whole milliseconds', { past_period: 'PT1S', forecast_frequency: '250ms', forecast_periods: 4 }]
]) {
    test(`WEA accepts ${name}`, () => assert.equal(weaValidationMessage({ ...base, ...settings }), null));
}

for (const [name, settings, message] of [
    ['too long weekly horizon', { forecast_periods: 169 }, /forecast horizon/i],
    ['too long half-hourly horizon', { forecast_frequency: '30min', forecast_periods: 337 }, /forecast horizon/i],
    ['too long two-hourly horizon', { forecast_frequency: '2h', forecast_periods: 85 }, /forecast horizon/i],
    ['zero count', { past_count: 0 }, /between 1 and 100/],
    ['excess count', { past_count: 101 }, /between 1 and 100/],
    ['fractional count', { past_count: 1.5 }, /whole number/],
    ['calendar month', { past_period: 'P1M' }, /Months and years/],
    ['calendar year', { past_period: 'P1Y' }, /Months and years/],
    ['zero past period', { past_period: 'P0D' }, /positive fixed/],
    ['empty past period', { past_period: '' }, /positive fixed/],
    ['zero frequency', { forecast_frequency: '0h' }, /Time between/],
    ['negative frequency', { forecast_frequency: '-1h' }, /Time between/],
    ['zero horizon', { forecast_periods: 0 }, /positive whole/],
    ['fractional horizon', { forecast_periods: 1.5 }, /positive whole/],
    ['nonfinite horizon', { forecast_periods: Infinity }, /positive whole/]
]) {
    test(`WEA explains ${name}`, () => assert.match(weaValidationMessage({ ...base, ...settings }), message));
}

test('API shows the backend model validation reason without echoing submitted inputs', async () => {
    const response = new Response(
        JSON.stringify({
            detail: [{ msg: 'Value error, WEA forecast horizon must not exceed the past period', input: { private: 'do not display' } }]
        }),
        { status: 422 }
    );
    assert.equal(
        (await responseError(response, 'Could not save')).message,
        'Weighted Exponential Average forecast horizon must not exceed the past period'
    );
});
test('API combines and deduplicates multiple validation messages', async () => {
    const response = new Response(JSON.stringify({ detail: [{ msg: 'Bad lags' }, { msg: 'Bad lags' }, { msg: 'Bad horizon' }] }), {
        status: 422
    });
    assert.equal((await responseError(response, 'Could not save')).message, 'Bad lags Bad horizon');
});
test('API preserves a useful string reason', async () => {
    assert.equal(
        (
            await responseError(
                new Response(JSON.stringify({ detail: 'Target already has an enabled configuration' }), { status: 400 }),
                'Could not save'
            )
        ).message,
        'Target already has an enabled configuration'
    );
});
test('API identifies the user-facing field for a numeric bound error', async () => {
    const response = new Response(
        JSON.stringify({ detail: [{ loc: ['body', 'xgboost', 'forecast_periods'], msg: 'Input should be greater than or equal to 1' }] }),
        { status: 422 }
    );
    assert.equal(
        (await responseError(response, 'Could not save')).message,
        'Forecasted datapoints: Input should be greater than or equal to 1'
    );
});
for (const [name, body] of [
    ['HTML proxy response', '<html>Error</html>'],
    ['empty response', ''],
    ['unexpected JSON', '{}'],
    ['malformed detail', '{"detail":[null,42,{}]}']
]) {
    test(`API has a useful fallback for ${name}`, async () => {
        assert.equal((await responseError(new Response(body, { status: 502 }), 'Could not save')).message, 'Could not save (502)');
    });
}

const { parseCovariateLags } = sourceExports('pages/model-configs/covariate-validation.ts');
for (const [text, latest] of [
    ['24', -24],
    ['[-23]', -24],
    ['[-24, -1]', -24],
    ['', -1]
]) {
    test(`Past regressor rejects ${JSON.stringify(text)} with latest step ${latest}`, () =>
        assert.throws(() => parseCovariateLags(text, 'past', latest)));
}
for (const [text, latest, expected] of [
    ['24', -1, 24],
    ['[-24]', -24, [-24]],
    ['[-25,-24]', -24, [-25, -24]]
]) {
    test(`Past regressor accepts ${text} with latest step ${latest}`, () =>
        assert.deepEqual(parseCovariateLags(text, 'past', latest), expected));
}

for (const [name, realms, expected] of [
    ['default realm fallback', { default: { styles: ':root { --or-app-color4: #713abc; }' } }, '#713abc'],
    [
        'explicit realm override',
        { default: { styles: '--or-app-color4: #713abc;' }, gems: { styles: '--or-app-color4: #123456;' } },
        '#123456'
    ]
]) {
    test(`Theme applies ${name}`, async () => {
        const properties = new Map();
        const core = {
            DefaultColor1: '#ffffff',
            DefaultColor2: '#eeeeee',
            DefaultColor3: '#333333',
            DefaultColor4: '#222222',
            DefaultColor5: '#111111',
            DefaultColor6: '#000000',
            manager: { rest: { api: { ConfigurationResource: { getManagerConfig: async () => ({ data: { realms } }) } } } }
        };
        const { setRealmTheme } = sourceExports(
            'common/theme.ts',
            { '@openremote/core': core },
            { body: { style: { setProperty: (key, value) => properties.set(key, value) } } }
        );
        await setRealmTheme('gems');
        assert.equal(properties.get('--or-app-color4'), expected);
    });
}

test('Initial realm update preserves the current configuration breadcrumb', () => {
    const decorator = () => () => undefined;
    const { BreadcrumbNav } = sourceExports('components/breadcrumb-nav.ts', {
        lit: { LitElement: class {}, css: () => undefined },
        'lit/decorators.js': { customElement: decorator, property: decorator, state: decorator },
        '../common/util': { getRootPath: () => '/services/ml-forecast/ui' },
        '../common/constants': { IS_EMBEDDED: false }
    });
    const subject = new BreadcrumbNav();
    subject.handleLocationChange({
        detail: {
            location: {
                pathname: '/services/ml-forecast/ui/gems/configs/configuration-id',
                params: { realm: 'gems', id: 'configuration-id' }
            }
        }
    });
    subject.realm = 'gems';
    subject.willUpdate(new Map([['realm', '']]));
    assert.deepEqual(
        subject.parts.map((part) => part.name),
        ['Forecasting Service', 'Configurations', 'configuration-id']
    );
    assert.equal(subject.parts.at(-1).path, '/services/ml-forecast/ui/gems/configs/configuration-id');
});

test('Direct configuration loading preserves its breadcrumb before the router event', () => {
    const decorator = () => () => undefined;
    const { BreadcrumbNav } = sourceExports(
        'components/breadcrumb-nav.ts',
        {
            lit: { LitElement: class {}, css: () => undefined },
            'lit/decorators.js': { customElement: decorator, property: decorator, state: decorator },
            '../common/util': { getRootPath: () => '/services/ml-forecast/ui' },
            '../common/constants': { IS_EMBEDDED: false }
        },
        undefined,
        { location: { pathname: '/services/ml-forecast/ui/gems/configs/configuration-id' } }
    );
    const subject = new BreadcrumbNav();
    subject.realm = 'gems';
    subject.willUpdate(new Map([['realm', '']]));
    assert.deepEqual(
        subject.parts.map((part) => part.name),
        ['Forecasting Service', 'Configurations', 'configuration-id']
    );
});
