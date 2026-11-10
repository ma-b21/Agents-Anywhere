/* eslint-disable */
/**
 * Generated from protocol 1.0 artifact typed-form.
 * Do not edit by hand; run `yarn protocol:generate`.
 */

export type Component = "typedForm"
/**
 * @minItems 1
 * @maxItems 64
 */
export type Fields = [
  TypedStringField | TypedNumberField | TypedBooleanField | TypedMultiselectField,
  ...(TypedStringField | TypedNumberField | TypedBooleanField | TypedMultiselectField)[],
]
export type Custom = boolean
export type Default = string | null
export type Description = string | null
export type Format = ("email" | "uri" | "date" | "date-time") | null
export type Key = string
export type Maxlength = number
export type Minlength = number
export type Options = TypedFormOption[] | null
export type Description1 = string | null
export type Label = string
export type Value = string
export type Pattern = string | null
export type Placeholder = string | null
export type Required = boolean
export type Title = string | null
export type Type = "string"
export type Key1 = string
export type Op = "eq" | "neq"
export type Value1 = string | number | number | boolean
/**
 * @maxItems 32
 */
export type When = TypedFormWhen[]
export type Default1 = number | number | null
export type Description2 = string | null
export type Key2 = string
export type Maximum = number | number
export type Minimum = number | number
export type Required1 = boolean
export type Title1 = string | null
export type Type1 = "number" | "integer"
/**
 * @maxItems 32
 */
export type When1 = TypedFormWhen[]
export type Default2 = boolean | null
export type Description3 = string | null
export type Key3 = string
export type Required2 = boolean
export type Title2 = string | null
export type Type2 = "boolean"
/**
 * @maxItems 32
 */
export type When2 = TypedFormWhen[]
export type Custom1 = boolean
export type Default3 = string[] | null
export type Description4 = string | null
export type Key4 = string
export type Maxitems = number
export type Minitems = number
/**
 * @maxItems 128
 */
export type Options1 = TypedFormOption[]
export type Required3 = boolean
export type Title3 = string | null
export type Type3 = "multiselect"
/**
 * @maxItems 32
 */
export type When3 = TypedFormWhen[]
export type Version = 1

export interface TypedForm {
  component: Component
  fields: Fields
  version: Version
}
export interface TypedStringField {
  custom?: Custom
  default?: Default
  description?: Description
  format?: Format
  key: Key
  maxLength?: Maxlength
  minLength?: Minlength
  options?: Options
  pattern?: Pattern
  placeholder?: Placeholder
  required?: Required
  title?: Title
  type: Type
  when?: When
}
export interface TypedFormOption {
  description?: Description1
  label: Label
  value: Value
}
export interface TypedFormWhen {
  key: Key1
  op: Op
  value: Value1
}
export interface TypedNumberField {
  default?: Default1
  description?: Description2
  key: Key2
  maximum?: Maximum
  minimum?: Minimum
  required?: Required1
  title?: Title1
  type: Type1
  when?: When1
}
export interface TypedBooleanField {
  default?: Default2
  description?: Description3
  key: Key3
  required?: Required2
  title?: Title2
  type: Type2
  when?: When2
}
export interface TypedMultiselectField {
  custom?: Custom1
  default?: Default3
  description?: Description4
  key: Key4
  maxItems?: Maxitems
  minItems?: Minitems
  options: Options1
  required?: Required3
  title?: Title3
  type: Type3
  when?: When3
}
