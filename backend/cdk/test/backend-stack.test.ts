import * as cdk from 'aws-cdk-lib';
import { Match, Template } from 'aws-cdk-lib/assertions';
import {
  AGENT_RUNTIME_ROLE_NAME, BackendStack, FUNCTION_NAMES, PRE_TOKEN_FUNCTION_NAME, marshall,
} from '../lib/backend-stack';

const template = Template.fromStack(
  new BackendStack(new cdk.App(), 'Test', {
    env: { account: '111111111111', region: 'eu-north-1' }, userPoolId: 'eu-north-1_TESTPOOL',
  }),
);

type Statement = { Action: string | string[]; Resource: unknown };

/** All IAM actions granted to the role of the given function. */
function actionsFor(functionName: string): string[] {
  const fn = Object.values(template.findResources('AWS::Lambda::Function', {
    Properties: { FunctionName: functionName },
  }))[0] as { Properties: { Role: { 'Fn::GetAtt': [string, string] } } };
  const roleId = fn.Properties.Role['Fn::GetAtt'][0];
  const policies = Object.values(template.findResources('AWS::IAM::Policy')) as {
    Properties: { Roles: { Ref: string }[]; PolicyDocument: { Statement: Statement[] } };
  }[];
  return policies
    .filter((p) => p.Properties.Roles.some((r) => r.Ref === roleId))
    .flatMap((p) => p.Properties.PolicyDocument.Statement)
    .flatMap((s) => (Array.isArray(s.Action) ? s.Action : [s.Action]))
    .sort();
}

describe('tool functions', () => {
  test.each(Object.values(FUNCTION_NAMES))('%s has a fixed name, tracing and a bounded timeout', (name) => {
    template.hasResourceProperties('AWS::Lambda::Function', {
      FunctionName: name,
      Runtime: 'python3.13',
      Timeout: 10,
      TracingConfig: { Mode: 'Active' },
    });
  });

  // (CDK's deploy-time seeding provider has its own role; only the tool roles are checked.)
  test('no tool function uses the broad AWSLambdaBasicExecutionRole', () => {
    const toolRoles = Object.values(template.findResources('AWS::IAM::Role', {
      Properties: { Description: Match.stringLikeRegexp('^Execution role for cs-') },
    }));
    expect(toolRoles).toHaveLength(Object.keys(FUNCTION_NAMES).length);
    expect(JSON.stringify(toolRoles)).not.toContain('AWSLambdaBasicExecutionRole');
  });

  test('refund limit is passed to the refund function', () => {
    template.hasResourceProperties('AWS::Lambda::Function', {
      FunctionName: FUNCTION_NAMES.refundCustomer,
      Environment: { Variables: Match.objectLike({ MAX_REFUND_DOLLARS: '1000' }) },
    });
  });
});

describe('least privilege', () => {
  const logs = ['logs:CreateLogStream', 'logs:PutLogEvents'];
  const xray = ['xray:PutTelemetryRecords', 'xray:PutTraceSegments'];

  test('get_order_status can only read orders', () => {
    expect(actionsFor(FUNCTION_NAMES.orderStatus)).toEqual([...logs, 'dynamodb:GetItem', ...xray].sort());
  });

  test('get_customer_info can only read customers', () => {
    expect(actionsFor(FUNCTION_NAMES.customerInfo)).toEqual([...logs, 'dynamodb:GetItem', ...xray].sort());
  });

  test('refund_customer can read/update orders and read/put refunds, nothing else', () => {
    const actions = actionsFor(FUNCTION_NAMES.refundCustomer);
    expect(new Set(actions)).toEqual(new Set([
      ...logs, ...xray, 'dynamodb:GetItem', 'dynamodb:UpdateItem', 'dynamodb:PutItem',
    ]));
    expect(actions).not.toContain('dynamodb:DeleteItem');
    expect(actions).not.toContain('dynamodb:Scan');
  });

  test('check_warranty has no data access', () => {
    expect(actionsFor(FUNCTION_NAMES.checkWarranty).filter((a) => a.startsWith('dynamodb:'))).toEqual([]);
  });

  test('no wildcard DynamoDB actions anywhere', () => {
    expect(JSON.stringify(template.findResources('AWS::IAM::Policy'))).not.toMatch(/dynamodb:\*/);
  });
});

describe('seed data', () => {
  test('order 123 is seeded as DELAYED', () => {
    const seeds = JSON.stringify(template.findResources('Custom::AWS'));
    expect(seeds).toContain('DELAYED');
    expect(seeds).toContain('\\"order_id\\":{\\"S\\":\\"123\\"}');
  });

  test('marshall converts nested values to DynamoDB JSON', () => {
    expect(marshall({ a: 'x', n: 2, b: true, l: [1], z: null })).toEqual({
      M: { a: { S: 'x' }, n: { N: '2' }, b: { BOOL: true }, l: { L: [{ N: '1' }] }, z: { NULL: true } },
    });
  });
});

describe('agent runtime role', () => {
  const policy = () => {
    const role = Object.entries(template.findResources('AWS::IAM::Role', {
      Properties: { RoleName: AGENT_RUNTIME_ROLE_NAME },
    }));
    expect(role).toHaveLength(1);
    const [roleId] = role[0];
    const policies = Object.values(template.findResources('AWS::IAM::Policy')) as {
      Properties: { Roles: { Ref: string }[]; PolicyDocument: { Statement: (Statement & { Sid: string })[] } };
    }[];
    return policies.filter((p) => p.Properties.Roles.some((r) => r.Ref === roleId))
      .flatMap((p) => p.Properties.PolicyDocument.Statement);
  };
  const actions = () => policy().flatMap((s) => (Array.isArray(s.Action) ? s.Action : [s.Action]));

  test('has a fixed name and can only be assumed by AgentCore in this account', () => {
    template.hasResourceProperties('AWS::IAM::Role', {
      RoleName: AGENT_RUNTIME_ROLE_NAME,
      AssumeRolePolicyDocument: {
        Statement: [Match.objectLike({
          Principal: { Service: 'bedrock-agentcore.amazonaws.com' },
          Condition: Match.objectLike({ StringEquals: { 'aws:SourceAccount': '111111111111' } }),
        })],
      },
    });
  });

  test('model access is limited to Nova 2 Lite', () => {
    const invoke = policy().find((s) => s.Sid === 'InvokeNova2Lite')!;
    const resources = JSON.stringify(invoke.Resource);
    expect(resources).toContain('inference-profile/eu.amazon.nova-2-lite-v1:0');
    expect(resources).not.toMatch(/foundation-model\/\*|inference-profile\/\*/);
  });

  test('drops the unused grants of the generated role', () => {
    const granted = actions();
    for (const unused of ['bedrock-agentcore:CreateConfigurationBundle', 'bedrock-agentcore:GetResourceOauth2Token',
      'bedrock-agentcore:GetResourceApiKey', 'bedrock-agentcore:DeleteMemoryRecord', 'secretsmanager:GetSecretValue']) {
      expect(granted).not.toContain(unused);
    }
  });

  test('long-term memory is read only and excludes the facts namespace', () => {
    const memory = JSON.stringify(policy().filter((s) => s.Sid.startsWith('RetrieveMemoryRecords')));
    expect(memory).toContain('/users/*/preferences');
    expect(memory).not.toContain('/facts');
  });

  test('wildcard resources are used only for actions without resource-level permissions', () => {
    const wildcard = policy().filter((s) => s.Resource === '*')
      .flatMap((s) => (Array.isArray(s.Action) ? s.Action : [s.Action]));
    expect(wildcard.sort()).toEqual(['logs:DescribeLogGroups', 'xray:PutTelemetryRecords', 'xray:PutTraceSegments']);
  });
});

describe('pre token generation trigger', () => {
  test('has a fixed name and only logging permissions', () => {
    template.hasResourceProperties('AWS::Lambda::Function', {
      FunctionName: PRE_TOKEN_FUNCTION_NAME,
      Handler: 'auth.pre_token_generation.handler',
    });
    expect(actionsFor(PRE_TOKEN_FUNCTION_NAME)).toEqual(['logs:CreateLogStream', 'logs:PutLogEvents']);
  });

  test('can only be invoked by the project user pool', () => {
    template.hasResourceProperties('AWS::Lambda::Permission', {
      Principal: 'cognito-idp.amazonaws.com',
      SourceAccount: '111111111111',
      SourceArn: 'arn:aws:cognito-idp:eu-north-1:111111111111:userpool/eu-north-1_TESTPOOL',
    });
  });
});
