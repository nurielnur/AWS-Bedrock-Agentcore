import * as cdk from 'aws-cdk-lib';
import { Match, Template } from 'aws-cdk-lib/assertions';
import { BackendStack, FUNCTION_NAMES, marshall } from '../lib/backend-stack';

const template = Template.fromStack(
  new BackendStack(new cdk.App(), 'Test', { env: { account: '111111111111', region: 'eu-north-1' } }),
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
