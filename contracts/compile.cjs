/* Reproducible Solidity artifacts. Author: MU JIAN. */
const fs = require('node:fs');
const path = require('node:path');
const crypto = require('node:crypto');
const solc = process.argv[2] ? require(path.resolve(process.argv[2])) : require('solc');
if (!solc.version().startsWith('0.8.30+')) throw new Error('solc 0.8.30 is required');
const names = ['DelegatedPayments.sol', 'TestRecipients.sol'];
const sources = Object.fromEntries(names.map(name => [name, {content: fs.readFileSync(path.join(__dirname, name), 'utf8')}]));
const settings = {optimizer: {enabled: true, runs: 200}, evmVersion: 'paris', outputSelection: {'*': {'*': ['abi', 'evm.bytecode.object', 'evm.deployedBytecode.object']}}};
const output = JSON.parse(solc.compile(JSON.stringify({language: 'Solidity', sources, settings})));
for (const diagnostic of output.errors || []) {
  if (diagnostic.severity === 'error' || diagnostic.severity === 'warning') throw new Error(diagnostic.formattedMessage);
}
fs.mkdirSync(path.join(__dirname, 'artifacts'), {recursive: true});
for (const name of names) {
  for (const [contractName, result] of Object.entries(output.contracts[name])) {
    if (!result.evm.bytecode.object) continue;
    const artifact = {contractName, source: name, sourceSha256: crypto.createHash('sha256').update(sources[name].content).digest('hex'), compiler: solc.version(), evmVersion: settings.evmVersion, optimizer: settings.optimizer, abi: result.abi, bytecode: '0x' + result.evm.bytecode.object, deployedBytecode: '0x' + result.evm.deployedBytecode.object};
    fs.writeFileSync(path.join(__dirname, 'artifacts', contractName + '.json'), JSON.stringify(artifact, null, 2) + '\n');
    process.stdout.write(`Compiled ${contractName}\n`);
  }
}
