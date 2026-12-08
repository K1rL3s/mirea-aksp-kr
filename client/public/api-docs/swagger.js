const publicDocs = location.pathname.startsWith('/api-docs/')
const accessFilter = document.querySelector('#access-filter')

async function loadDocs() {
  const response = await fetch(publicDocs ? '/api-docs/openapi.json' : '/openapi.json')
  if (!response.ok) throw new Error(response.status)
  const spec = await response.json()
  document.title = spec.info.title

  const ui = SwaggerUIBundle({
    spec,
    dom_id: '#swagger-ui',
    deepLinking: true,
    docExpansion: 'list',
    displayRequestDuration: publicDocs,
    defaultModelsExpandDepth: -1,
    supportedSubmitMethods: publicDocs ? ['get', 'post', 'put'] : [],
    validatorUrl: null,
  })

  if (!publicDocs) return
  document.querySelector('.docs-nav').hidden = false
  accessFilter.addEventListener('change', () => {
    const selected = accessFilter.value
    const paths = {}
    for (const [path, methods] of Object.entries(spec.paths)) {
      const visible = Object.entries(methods).filter(([, operation]) =>
        ['public', 'authenticated', selected].includes(operation['x-access']),
      )
      if (visible.length) paths[path] = Object.fromEntries(visible)
    }
    ui.specActions.updateJsonSpec(selected === 'all' ? spec : { ...spec, paths })
  })
}

loadDocs().catch(() => {
  document.querySelector('#docs-error').hidden = false
})
