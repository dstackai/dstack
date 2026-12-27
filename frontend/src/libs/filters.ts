import type { PropertyFilterProps } from 'components';

export const tokensToSearchParams = <RequestParamsKeys extends string>(
    tokens: PropertyFilterProps.Query['tokens'],
    onlyActive?: boolean,
) => {
    const params = new URLSearchParams();

    tokens.forEach((token) => {
        if (token.propertyKey) {
            params.append(token.propertyKey as RequestParamsKeys, token.value);
        }
    });

    if (onlyActive) {
        params.append('only_active', 'true');
    }

    return params;
};

export type RequestParam = string | { min: number } | { max: number };

export const getNamePatternFilterRequestParams = (filteringText: string, limit: number) => {
    return {
        ...(filteringText ? { name_pattern: filteringText } : {}),
        limit,
    };
};

export const getTokenAwareNamePatternFilterRequestParams = <PropertyKey extends string>({
    filteringText,
    limit,
    propertyKey,
    tokens,
}: {
    filteringText: string;
    limit: number;
    propertyKey: PropertyKey;
    tokens: PropertyFilterProps.Query['tokens'];
}) => {
    const matchingExistingToken = tokens.some((token) => {
        return token.propertyKey === propertyKey && typeof token.value === 'string' && token.value === filteringText;
    });

    return getNamePatternFilterRequestParams(matchingExistingToken ? '' : filteringText, limit);
};

const convertTokenValueToRequestParam = (token: PropertyFilterProps.Query['tokens'][number]): RequestParam => {
    const { value, operator } = token;

    if (operator === '>=') {
        return { min: Number(value) };
    }

    if (operator === '<=') {
        return { max: Number(value) };
    }

    return value;
};

export const tokensToRequestParams = <RequestParamsKeys extends string>({
    tokens,
    arrayFieldKeys,
}: {
    tokens: PropertyFilterProps.Query['tokens'];
    arrayFieldKeys?: RequestParamsKeys[];
}) => {
    return tokens.reduce<Record<RequestParamsKeys, RequestParam | string[]>>(
        (acc, token) => {
            const propertyKey = token.propertyKey as RequestParamsKeys;

            if (!propertyKey) {
                return acc;
            }

            const convertedValue = convertTokenValueToRequestParam(token);

            if (arrayFieldKeys?.includes(propertyKey)) {
                if (Array.isArray(acc[propertyKey])) {
                    acc[propertyKey].push(convertedValue as string);
                } else {
                    acc[propertyKey] = [convertedValue as string];
                }

                return acc;
            }

            acc[propertyKey] = convertedValue;

            return acc;
        },
        {} as Record<RequestParamsKeys, RequestParam>,
    );
};

export const EMPTY_QUERY: PropertyFilterProps.Query = {
    tokens: [],
    operation: 'and',
};

export const requestParamsToTokens = <RequestParamsKeys extends string>({
    searchParams,
    filterKeys,
    defaultFilterValues,
}: {
    searchParams: URLSearchParams;
    filterKeys: Record<string, RequestParamsKeys>;
    defaultFilterValues?: Partial<Record<RequestParamsKeys, string | string[]>>;
}): PropertyFilterProps.Query => {
    const tokens = [];
    const filterKeysValues = Object.values(filterKeys);

    if (defaultFilterValues) {
        Object.keys(defaultFilterValues).forEach((defaultFilterKey) => {
            // eslint-disable-next-line @typescript-eslint/ban-ts-comment
            // @ts-expect-error
            const defaultFilterValue: string[] = Array.isArray(defaultFilterValues[defaultFilterKey])
                ? // eslint-disable-next-line @typescript-eslint/ban-ts-comment
                  // @ts-expect-error
                  defaultFilterValues[defaultFilterKey]
                : // eslint-disable-next-line @typescript-eslint/ban-ts-comment
                  // @ts-expect-error
                  [defaultFilterValues[defaultFilterKey]];

            defaultFilterValue.forEach((value) => {
                tokens.push({ propertyKey: defaultFilterKey, operator: '=', value: value });
            });
        });
    }

    // eslint-disable-next-line @typescript-eslint/ban-ts-comment
    // @ts-ignore
    for (const [paramKey, paramValue] of searchParams.entries()) {
        if (filterKeysValues.includes(paramKey)) {
            tokens.push({ propertyKey: paramKey, operator: '=', value: paramValue });
        }
    }

    if (!tokens.length) {
        return EMPTY_QUERY;
    }

    return {
        ...EMPTY_QUERY,
        tokens,
    };
};

export const requestParamsToArray = <Key extends string>({
    searchParams,
    paramName,
}: {
    searchParams: URLSearchParams;
    paramName: Key;
}) => {
    const paramValues: string[] = [];
    // eslint-disable-next-line @typescript-eslint/ban-ts-comment
    // @ts-ignore

    for (const [paramKey, paramValue] of searchParams.entries()) {
        if (paramKey === paramName) {
            paramValues.push(paramValue);
        }
    }

    return paramValues;
};

/**
 * Opens the list of values of a property in a property filter.
 * Cloudscape only exposes focus. Entering "Property = " opens its list of values.
 */
export const openPropertyFilterValues = (propertyFilter: PropertyFilterProps.Ref | null, propertyLabel: string) => {
    if (!propertyFilter) return;
    propertyFilter.focus();

    const input = document.activeElement;
    const setInputValue = Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value')?.set;

    if (!(input instanceof HTMLInputElement) || !setInputValue) {
        return;
    }

    setInputValue.call(input, `${propertyLabel} = `);
    input.dispatchEvent(new Event('input', { bubbles: true }));
};
