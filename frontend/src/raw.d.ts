// Vite `?raw` imports: expose the file body as the default string export.
declare module '*?raw' {
  const content: string;
  export default content;
}
