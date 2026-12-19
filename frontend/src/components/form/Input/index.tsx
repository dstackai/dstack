import React from 'react';
import { Controller, FieldValues } from 'react-hook-form';
import FormField from '@cloudscape-design/components/form-field';
import Hotspot from '@cloudscape-design/components/hotspot';
import InputCSD, { InputProps } from '@cloudscape-design/components/input';
import { spaceFieldHorizontal } from '@cloudscape-design/design-tokens';

import { FormInputProps } from './types';

import styles from './styles.module.scss';

// Leaves room at the right edge for a 16px icon and an 8px gap before it.
const inlineActionInputStyle: InputProps.Style = {
    root: { paddingInline: `${spaceFieldHorizontal} calc(${spaceFieldHorizontal} + 24px)` },
};

export const FormInput = <T extends FieldValues>({
    name,
    control,
    rules,
    defaultValue,
    label,
    info,
    constraintText,
    description,
    secondaryControl,
    stretch,
    leftContent,
    hotspotId,
    inlineAction,
    onChange: onChangeProp,
    ...props
}: FormInputProps<T>) => {
    const renderInput = (renderProps: InputProps) => {
        if (!inlineAction) {
            return <InputCSD {...renderProps} />;
        }

        return (
            <div className={styles.withInlineAction}>
                <InputCSD {...renderProps} style={inlineActionInputStyle} />
                <div className={styles.inlineAction}>{inlineAction}</div>
            </div>
        );
    };

    return (
        <Controller
            name={name}
            control={control}
            rules={rules}
            defaultValue={defaultValue}
            render={({ field: { onChange, ...fieldRest }, fieldState: { error } }) => {
                return (
                    <FormField
                        description={description}
                        label={label}
                        info={info}
                        stretch={stretch}
                        constraintText={constraintText}
                        secondaryControl={secondaryControl}
                        errorText={error?.message}
                    >
                        {leftContent}

                        {hotspotId ? (
                            <Hotspot hotspotId={hotspotId}>
                                {renderInput({
                                    ...fieldRest,
                                    ...props,
                                    invalid: !!error,
                                    onChange: (event) => {
                                        onChange(event.detail.value);
                                        onChangeProp?.(event);
                                    },
                                })}
                            </Hotspot>
                        ) : (
                            renderInput({
                                ...fieldRest,
                                ...props,
                                invalid: !!error,
                                onChange: (event) => {
                                    onChange(event.detail.value);
                                    onChangeProp?.(event);
                                },
                            })
                        )}
                    </FormField>
                );
            }}
        />
    );
};
