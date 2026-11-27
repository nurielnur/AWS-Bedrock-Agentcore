#!/usr/bin/env node
import * as fs from 'fs';
import * as path from 'path';
import * as cdk from 'aws-cdk-lib';
import { BackendStack } from '../lib/backend-stack';

// Deploy to the same account/region as the AgentCore project.
function findUp(start: string, relative: string): string {
  for (let dir = start; dir !== path.dirname(dir); dir = path.dirname(dir)) {
    if (fs.existsSync(path.join(dir, relative))) return path.join(dir, relative);
  }
  throw new Error(`${relative} not found above ${start}`);
}
const targetsFile = findUp(__dirname, path.join('agentcore', 'aws-targets.json'));
const target = JSON.parse(fs.readFileSync(targetsFile, 'utf-8'))[0] as { account: string; region: string };

const app = new cdk.App();
new BackendStack(app, 'CustomerSupportBackend', {
  env: { account: target.account, region: target.region },
  description: 'Customer Support agent business tools (Lambda + DynamoDB) behind AgentCore Gateway',
  tags: { 'agentcore:project-name': 'CustomerSupport', component: 'backend' },
});
