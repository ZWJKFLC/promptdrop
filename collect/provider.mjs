import { readFileSync } from 'node:fs'
import { createCollect } from '@stapleport/collect'

const { network, treasury, request, operation } = JSON.parse(readFileSync(0, 'utf8'))
const client = createCollect({ network, treasury })
if (!['createOrder', 'checkOrder'].includes(operation)) throw new Error('Invalid operation')
process.stdout.write(JSON.stringify(await client[operation](request)))
