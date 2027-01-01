import { useCallback, useState } from 'react';
import { isElementDisabledOrHidden } from './focusable';

export interface FormValidationState<TField extends string = string> {
  touched: Partial<Record<TField, boolean>>;
  submitted: boolean;
  fieldErrors: Partial<Record<TField, string>>;
  formError: string | null;
}

export function createFormValidationState<TField extends string = string>(
  initial?: Partial<FormValidationState<TField>>,
): FormValidationState<TField> {
  return {
    touched: initial?.touched ? { ...initial.touched } : {},
    submitted: initial?.submitted ?? false,
    fieldErrors: initial?.fieldErrors ? { ...initial.fieldErrors } : {},
    formError: initial?.formError ?? null,
  };
}

export function touchFieldState<TField extends string>(
  state: FormValidationState<TField>,
  field: TField,
): FormValidationState<TField> {
  if (state.touched[field]) {
    return state;
  }
  return {
    ...state,
    touched: { ...state.touched, [field]: true },
  };
}

export function submitFormState<TField extends string>(
  state: FormValidationState<TField>,
): FormValidationState<TField> {
  if (state.submitted) {
    return state;
  }
  return {
    ...state,
    submitted: true,
  };
}

export function clearFieldErrorState<TField extends string>(
  state: FormValidationState<TField>,
  field?: TField,
  clearFormError = true,
): FormValidationState<TField> {
  const hasFieldErr = field !== undefined && Boolean(state.fieldErrors[field]);
  const hasFormErr = clearFormError && state.formError !== null;
  if (!hasFieldErr && !hasFormErr) {
    return state;
  }
  const nextFieldErrors = hasFieldErr ? { ...state.fieldErrors } : state.fieldErrors;
  if (field !== undefined && hasFieldErr) {
    delete nextFieldErrors[field];
  }
  return {
    ...state,
    fieldErrors: nextFieldErrors,
    formError: clearFormError ? null : state.formError,
  };
}

export function setFieldErrorState<TField extends string>(
  state: FormValidationState<TField>,
  field: TField,
  message: string | null,
  options?: { formError?: string | null; markSubmitted?: boolean },
): FormValidationState<TField> {
  const nextFieldErrors = { ...state.fieldErrors };
  if (message) {
    nextFieldErrors[field] = message;
  } else {
    delete nextFieldErrors[field];
  }
  return {
    ...state,
    submitted: options?.markSubmitted ? true : state.submitted,
    fieldErrors: nextFieldErrors,
    formError: options && 'formError' in options ? (options.formError ?? null) : state.formError,
  };
}

export function setValidationErrorsState<TField extends string>(
  state: FormValidationState<TField>,
  fieldErrors: Partial<Record<TField, string>>,
  formError: string | null = null,
  markSubmitted = true,
): FormValidationState<TField> {
  const cleaned: Partial<Record<TField, string>> = {};
  for (const [key, value] of Object.entries(fieldErrors) as Array<[TField, string | undefined]>) {
    if (value) {
      cleaned[key] = value;
    }
  }
  return {
    ...state,
    submitted: markSubmitted ? true : state.submitted,
    fieldErrors: cleaned,
    formError,
  };
}

export function resolveActiveFormError<TField extends string>(
  state: FormValidationState<TField>,
): string | null {
  for (const message of Object.values(state.fieldErrors)) {
    if (typeof message === 'string' && message.trim()) {
      return message;
    }
  }
  return state.formError;
}

export function resolveVisibleFieldError<TField extends string>(
  state: FormValidationState<TField>,
  field: TField,
  externalError?: string | null,
): string | null {
  if (state.fieldErrors[field]) {
    return state.fieldErrors[field] ?? null;
  }
  if ((state.touched[field] || state.submitted) && externalError) {
    return externalError;
  }
  return null;
}

export interface FieldAriaProps {
  'aria-invalid'?: true;
  'aria-describedby'?: string;
}

export function buildFieldAriaProps(options: {
  invalid: boolean;
  errorId?: string | false | null;
  hintIds?: ReadonlyArray<string | false | null | undefined>;
}): FieldAriaProps {
  const ids: string[] = [];
  if (options.hintIds) {
    for (const id of options.hintIds) {
      if (id && !ids.includes(id)) {
        ids.push(id);
      }
    }
  }
  if (options.invalid && options.errorId && !ids.includes(options.errorId)) {
    ids.push(options.errorId);
  }
  return {
    'aria-invalid': options.invalid ? true : undefined,
    'aria-describedby': ids.length > 0 ? ids.join(' ') : undefined,
  };
}

export function resolveFieldAriaProps<TField extends string>(
  state: FormValidationState<TField>,
  field: TField,
  options?: {
    errorId?: string | false | null;
    hintIds?: ReadonlyArray<string | false | null | undefined>;
    externalError?: string | null;
    displayedError?: string | null;
  },
): FieldAriaProps {
  const fieldError = resolveVisibleFieldError(state, field, options?.externalError);
  const invalid = Boolean(fieldError);
  const hasDisplayedError = options !== undefined && 'displayedError' in options;
  const shouldDescribeError =
    invalid &&
    (hasDisplayedError
      ? Boolean(options.displayedError) && fieldError === options.displayedError
      : !options?.externalError
        ? fieldError === resolveActiveFormError(state)
        : true);
  return buildFieldAriaProps({
    invalid,
    errorId: shouldDescribeError ? options?.errorId : undefined,
    hintIds: options?.hintIds,
  });
}

/**
 * Finds and focuses the first visible, enabled control with `aria-invalid="true"`
 * inside `container` (Document, Element, or ShadowRoot).
 */
export function focusFirstInvalidField(
  container: ParentNode | null | undefined,
  options?: { selector?: string; preventScroll?: boolean },
): HTMLElement | null {
  if (!container || typeof container.querySelectorAll !== 'function') {
    return null;
  }
  const selector = options?.selector ?? '[aria-invalid="true"]';
  const candidates = Array.from(container.querySelectorAll<HTMLElement>(selector));
  for (const el of candidates) {
    if (isElementDisabledOrHidden(el, false)) {
      continue;
    }
    try {
      el.scrollIntoView?.({ block: 'nearest', inline: 'nearest' });
    } catch {
      // Ignore in environments without scrollIntoView options support.
    }
    if (typeof el.focus === 'function') {
      if (options?.preventScroll !== undefined) {
        el.focus({ preventScroll: options.preventScroll });
      } else {
        el.focus();
      }
      return el;
    }
  }
  return null;
}

/**
 * Schedules `focusFirstInvalidField` on the next animation frame (or microtask in non-browser envs)
 * so React state updates that apply `aria-invalid="true"` have committed to the DOM.
 */
export function scheduleFocusFirstInvalidField(
  getContainer: () => ParentNode | null | undefined,
  options?: { selector?: string; preventScroll?: boolean },
): void {
  const run = () => {
    focusFirstInvalidField(getContainer(), options);
  };
  if (typeof requestAnimationFrame === 'function') {
    requestAnimationFrame(run);
  } else {
    queueMicrotask(run);
  }
}

export function useFormValidation<TField extends string = string>() {
  const [state, setState] = useState<FormValidationState<TField>>(() =>
    createFormValidationState<TField>(),
  );

  const markTouched = useCallback((field: TField) => {
    setState((prev) => touchFieldState(prev, field));
  }, []);

  const markSubmitted = useCallback(() => {
    setState((prev) => submitFormState(prev));
  }, []);

  const clearFieldError = useCallback((field?: TField, clearFormError = true) => {
    setState((prev) => clearFieldErrorState(prev, field, clearFormError));
  }, []);

  const setFieldError = useCallback(
    (
      field: TField,
      message: string | null,
      options?: { formError?: string | null; markSubmitted?: boolean },
    ) => {
      setState((prev) => setFieldErrorState(prev, field, message, options));
    },
    [],
  );

  const setFieldErrors = useCallback(
    (
      fieldErrors: Partial<Record<TField, string>>,
      formError: string | null = null,
      markSubmittedFlag = true,
    ) => {
      setState((prev) =>
        setValidationErrorsState(prev, fieldErrors, formError, markSubmittedFlag),
      );
    },
    [],
  );

  const setFormError = useCallback((message: string | null) => {
    setState((prev) => (prev.formError === message ? prev : { ...prev, formError: message }));
  }, []);

  const reset = useCallback(() => {
    setState(createFormValidationState<TField>());
  }, []);

  const getVisibleFieldError = useCallback(
    (field: TField, externalError?: string | null): string | null =>
      resolveVisibleFieldError(state, field, externalError),
    [state],
  );

  const isFieldInvalid = useCallback(
    (field: TField, externalError?: string | null): boolean =>
      Boolean(resolveVisibleFieldError(state, field, externalError)),
    [state],
  );

  const getFieldAriaProps = useCallback(
    (
      field: TField,
      options?: {
        errorId?: string | false | null;
        hintIds?: ReadonlyArray<string | false | null | undefined>;
        externalError?: string | null;
        displayedError?: string | null;
      },
    ): FieldAriaProps => resolveFieldAriaProps(state, field, options),
    [state],
  );

  return {
    touched: state.touched,
    submitted: state.submitted,
    fieldErrors: state.fieldErrors,
    formError: state.formError,
    activeError: resolveActiveFormError(state),
    markTouched,
    markSubmitted,
    clearFieldError,
    setFieldError,
    setFieldErrors,
    setFormError,
    getVisibleFieldError,
    isFieldInvalid,
    getFieldAriaProps,
    reset,
  };
}
