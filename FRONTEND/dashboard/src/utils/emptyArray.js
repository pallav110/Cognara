/**
 * A single shared empty array.
 *
 * Destructuring a query result with an inline default -- `const { data = [] }
 * = useSomethingQuery()` -- creates a brand-new array on every render while
 * `data` is still `undefined` (a skipped or not-yet-fetched query). Any
 * effect or memo that depends on that array then sees a new identity on
 * every render, so it re-runs, sets state, renders again, and the cycle
 * repeats until React gives up with "Maximum update depth exceeded".
 *
 * The trap: the array is *empty*, so `useMemo`/`useEffect` dependency
 * checks that compare by reference all see "something changed" while the
 * content never changes. The loop is invisible in the data and only shows
 * up as a console error.
 *
 * Use this constant instead:
 *
 *   const { data: connectionsData } = useGetConnectionsQuery();
 *   const connections = connectionsData ?? EMPTY_ARRAY;
 */
export const EMPTY_ARRAY = [];
