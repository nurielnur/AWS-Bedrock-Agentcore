import * as fs from 'fs';
import * as path from 'path';
import * as cdk from 'aws-cdk-lib';
import * as dynamodb from 'aws-cdk-lib/aws-dynamodb';
import * as iam from 'aws-cdk-lib/aws-iam';
import * as lambda from 'aws-cdk-lib/aws-lambda';
import * as logs from 'aws-cdk-lib/aws-logs';
import * as cr from 'aws-cdk-lib/custom-resources';
import { Construct } from 'constructs';

/** backend/ directory, found by walking up (works from lib/ under ts-jest and from dist/lib/). */
function findBackendRoot(start: string): string {
  for (let dir = start; dir !== path.dirname(dir); dir = path.dirname(dir)) {
    if (fs.existsSync(path.join(dir, 'lambdas', 'support_tools')) && fs.existsSync(path.join(dir, 'seed'))) {
      return dir;
    }
  }
  throw new Error(`backend/ root not found above ${start}`);
}

const BACKEND_ROOT = findBackendRoot(__dirname);
const lambdaSource = path.join(BACKEND_ROOT, 'lambdas');
const seedData = JSON.parse(fs.readFileSync(path.join(BACKEND_ROOT, 'seed', 'data.json'), 'utf-8')) as {
  orders: Record<string, unknown>[];
  customers: Record<string, unknown>[];
};

/** Fixed function names so agentcore.json can reference stable ARNs. */
export const FUNCTION_NAMES = {
  orderStatus: 'cs-get-order-status',
  customerInfo: 'cs-get-customer-info',
  refundCustomer: 'cs-refund-customer',
  checkWarranty: 'cs-check-warranty',
} as const;

export const MAX_REFUND_DOLLARS = 1000;

/** Cognito pre token generation trigger that adds the customer_id claim. */
export const PRE_TOKEN_FUNCTION_NAME = 'cs-pre-token-generation';

export interface BackendStackProps extends cdk.StackProps {
  /** Cognito user pool that issues the tokens for the Runtime and Gateway (it invokes the trigger). */
  readonly userPoolId: string;
}

interface ToolFunctionProps {
  functionName: string;
  handler: string;
  description: string;
  environment?: Record<string, string>;
}

/** Fixed role name so agentcore.json can reference a stable ARN. */
export const AGENT_RUNTIME_ROLE_NAME = 'CustomerSupportAgentRuntimeRole';
/** The only model the agent uses (app/CustomerSupport/model/load.py). */
export const AGENT_MODEL_ID = 'amazon.nova-2-lite-v1:0';
export const AGENT_INFERENCE_PROFILE_ID = `eu.${AGENT_MODEL_ID}`;
/** Regions the EU cross-region inference profile routes to (aws bedrock get-inference-profile). */
export const INFERENCE_PROFILE_REGIONS = ['eu-north-1', 'eu-west-1', 'eu-west-3', 'eu-central-1', 'eu-south-1', 'eu-south-2'];
/** Memory namespaces the agent reads (app/CustomerSupport/memory/session.py). */
export const AGENT_MEMORY_NAMESPACES = ['/users/*/preferences', '/summaries/*/*'];

export class BackendStack extends cdk.Stack {
  public readonly functions: Record<keyof typeof FUNCTION_NAMES, lambda.Function>;
  public readonly agentRuntimeRole: iam.Role;
  public readonly preTokenFunction: lambda.Function;

  constructor(scope: Construct, id: string, props: BackendStackProps) {
    super(scope, id, props);

    // --- Tables -------------------------------------------------------------------------
    // Demo data: tables are destroyed with the stack. In production, set RETAIN on the
    // refunds ledger.
    const tableDefaults = {
      billingMode: dynamodb.BillingMode.PAY_PER_REQUEST,
      encryption: dynamodb.TableEncryption.AWS_MANAGED,
      removalPolicy: cdk.RemovalPolicy.DESTROY,
    };

    const orders = new dynamodb.Table(this, 'OrdersTable', {
      ...tableDefaults,
      partitionKey: { name: 'order_id', type: dynamodb.AttributeType.STRING },
      pointInTimeRecoverySpecification: { pointInTimeRecoveryEnabled: true },
    });
    const customers = new dynamodb.Table(this, 'CustomersTable', {
      ...tableDefaults,
      partitionKey: { name: 'customer_id', type: dynamodb.AttributeType.STRING },
    });
    // Refund ledger, keyed by idempotency key: one record per refund operation.
    const refunds = new dynamodb.Table(this, 'RefundsTable', {
      ...tableDefaults,
      partitionKey: { name: 'idempotency_key', type: dynamodb.AttributeType.STRING },
      pointInTimeRecoverySpecification: { pointInTimeRecoveryEnabled: true },
    });

    // --- Tool functions (one function and one least-privilege role per tool) --------------
    const tableEnv = {
      ORDERS_TABLE: orders.tableName,
      CUSTOMERS_TABLE: customers.tableName,
      REFUNDS_TABLE: refunds.tableName,
    };

    const orderStatus = this.toolFunction('OrderStatus', {
      functionName: FUNCTION_NAMES.orderStatus,
      handler: 'support_tools.orders.handler',
      description: 'Tool get_order_status: order details and delay reason',
      // Fault injection for the observability investigation (FAULT-* order IDs only).
      // Remove FAULT_INJECTION in production.
      environment: { ORDERS_TABLE: tableEnv.ORDERS_TABLE, FAULT_INJECTION: 'enabled' },
    });
    const customerInfo = this.toolFunction('CustomerInfo', {
      functionName: FUNCTION_NAMES.customerInfo,
      handler: 'support_tools.customers.handler',
      description: 'Tool get_customer_info: customer profile',
      environment: { CUSTOMERS_TABLE: tableEnv.CUSTOMERS_TABLE },
    });
    const refundCustomer = this.toolFunction('RefundCustomer', {
      functionName: FUNCTION_NAMES.refundCustomer,
      handler: 'support_tools.refunds.handler',
      description: 'Tool refund_customer: idempotent refund',
      environment: {
        ORDERS_TABLE: tableEnv.ORDERS_TABLE,
        REFUNDS_TABLE: tableEnv.REFUNDS_TABLE,
        MAX_REFUND_DOLLARS: String(MAX_REFUND_DOLLARS),
      },
    });
    const checkWarranty = this.toolFunction('CheckWarranty', {
      functionName: FUNCTION_NAMES.checkWarranty,
      handler: 'support_tools.warranty.handler',
      description: 'Tool check_warranty: product warranty status',
    });

    // Least privilege: only the exact actions each tool needs, on only its tables.
    orders.grant(orderStatus, 'dynamodb:GetItem');
    customers.grant(customerInfo, 'dynamodb:GetItem');
    orders.grant(refundCustomer, 'dynamodb:GetItem', 'dynamodb:UpdateItem');
    refunds.grant(refundCustomer, 'dynamodb:GetItem', 'dynamodb:PutItem');
    // check_warranty uses a static catalog and gets no data access at all.

    this.functions = { orderStatus, customerInfo, refundCustomer, checkWarranty };

    // --- Identity: customer_id claim ---------------------------------------------------------
    // Cognito calls this trigger for every token. The user pool (in the Cognito prerequisites
    // stack, backend/cognito/user-pool.yaml) references it by its fixed name.
    this.preTokenFunction = this.preTokenGenerationFunction(props.userPoolId);

    // --- Seed demo data -------------------------------------------------------------------
    this.seed(orders, seedData.orders, 'order_id');
    this.seed(customers, seedData.customers, 'customer_id');

    // --- Agent runtime execution role ----------------------------------------------------
    // Replaces the broad role @aws/agentcore-cdk generates (see DESIGN_DECISIONS 12a).
    // agentcore.json references it by its fixed name through runtimes[].executionRoleArn.
    this.agentRuntimeRole = this.agentRuntimeExecutionRole();

    // --- Outputs --------------------------------------------------------------------------
    new cdk.CfnOutput(this, 'AgentRuntimeRoleArn', { value: this.agentRuntimeRole.roleArn });
    new cdk.CfnOutput(this, 'PreTokenFunctionArn', { value: this.preTokenFunction.functionArn });
    for (const [name, fn] of Object.entries(this.functions)) {
      new cdk.CfnOutput(this, `${name}FunctionArn`, { value: fn.functionArn });
    }
    new cdk.CfnOutput(this, 'OrdersTableName', { value: orders.tableName });
    new cdk.CfnOutput(this, 'CustomersTableName', { value: customers.tableName });
    new cdk.CfnOutput(this, 'RefundsTableName', { value: refunds.tableName });
  }

  private toolFunction(id: string, props: ToolFunctionProps): lambda.Function {
    const logGroup = new logs.LogGroup(this, `${id}Logs`, {
      logGroupName: `/aws/lambda/${props.functionName}`,
      retention: logs.RetentionDays.ONE_MONTH,
      removalPolicy: cdk.RemovalPolicy.DESTROY,
    });

    // Custom role instead of AWSLambdaBasicExecutionRole, which allows writing to any log group.
    const role = new iam.Role(this, `${id}Role`, {
      assumedBy: new iam.ServicePrincipal('lambda.amazonaws.com'),
      description: `Execution role for ${props.functionName}`,
    });
    role.addToPolicy(new iam.PolicyStatement({
      actions: ['logs:CreateLogStream', 'logs:PutLogEvents'],
      resources: [logGroup.logGroupArn],
    }));

    return new lambda.Function(this, `${id}Function`, {
      functionName: props.functionName,
      description: props.description,
      runtime: lambda.Runtime.PYTHON_3_13,
      architecture: lambda.Architecture.ARM_64,
      handler: props.handler,
      code: lambda.Code.fromAsset(lambdaSource, { exclude: ['**/__pycache__', '**/*.pyc'] }),
      memorySize: 256,
      timeout: cdk.Duration.seconds(10),
      role,
      logGroup,
      loggingFormat: lambda.LoggingFormat.JSON,
      applicationLogLevelV2: lambda.ApplicationLogLevel.INFO,
      tracing: lambda.Tracing.ACTIVE, // X-Ray spans for the observability investigation
      environment: props.environment,
    });
  }

  /** Pre token generation trigger: no AWS permissions beyond its own logs. */
  private preTokenGenerationFunction(userPoolId: string): lambda.Function {
    const logGroup = new logs.LogGroup(this, 'PreTokenLogs', {
      logGroupName: `/aws/lambda/${PRE_TOKEN_FUNCTION_NAME}`,
      retention: logs.RetentionDays.ONE_MONTH,
      removalPolicy: cdk.RemovalPolicy.DESTROY,
    });
    const role = new iam.Role(this, 'PreTokenRole', {
      assumedBy: new iam.ServicePrincipal('lambda.amazonaws.com'),
      description: `Cognito trigger role for ${PRE_TOKEN_FUNCTION_NAME}`,
    });
    role.addToPolicy(new iam.PolicyStatement({
      actions: ['logs:CreateLogStream', 'logs:PutLogEvents'],
      resources: [logGroup.logGroupArn],
    }));

    const fn = new lambda.Function(this, 'PreTokenFunction', {
      functionName: PRE_TOKEN_FUNCTION_NAME,
      description: 'Cognito pre token generation: adds the customer_id claim',
      runtime: lambda.Runtime.PYTHON_3_13,
      architecture: lambda.Architecture.ARM_64,
      handler: 'auth.pre_token_generation.handler',
      code: lambda.Code.fromAsset(lambdaSource, { exclude: ['**/__pycache__', '**/*.pyc'] }),
      memorySize: 128,
      timeout: cdk.Duration.seconds(5), // Cognito waits at most 5 s for a trigger
      role,
      logGroup,
      loggingFormat: lambda.LoggingFormat.JSON,
    });
    // Only this user pool may invoke it.
    fn.addPermission('CognitoInvoke', {
      principal: new iam.ServicePrincipal('cognito-idp.amazonaws.com'),
      sourceAccount: this.account,
      sourceArn: `arn:aws:cognito-idp:${this.region}:${this.account}:userpool/${userPoolId}`,
    });
    return fn;
  }

  /**
   * Least-privilege role for the AgentCore Runtime. Compared with the generated role it drops
   * configuration-bundle CRUD, API-key/OAuth token retrieval, Identity secrets, memory-record
   * deletion and the facts namespace, and scopes model access to Nova 2 Lite only.
   */
  private agentRuntimeExecutionRole(): iam.Role {
    const { account, region } = this;
    // The memory is created by the AgentCore stack after this one, so its ID suffix is unknown here.
    const memoryArn = `arn:aws:bedrock-agentcore:${region}:${account}:memory/CustomerSupport_SharedMemory-*`;

    const role = new iam.Role(this, 'AgentRuntimeRole', {
      roleName: AGENT_RUNTIME_ROLE_NAME,
      description: 'Least-privilege execution role for the CustomerSupport AgentCore Runtime',
      // Confused-deputy protection: only AgentCore in this account and region may assume it.
      assumedBy: new iam.ServicePrincipal('bedrock-agentcore.amazonaws.com').withConditions({
        StringEquals: { 'aws:SourceAccount': account },
        ArnLike: { 'aws:SourceArn': `arn:aws:bedrock-agentcore:${region}:${account}:*` },
      }),
    });

    const statements = [
      // Model: Nova 2 Lite through the EU inference profile, and the foundation model in each
      // region that profile can route to.
      new iam.PolicyStatement({
        sid: 'InvokeNova2Lite',
        actions: ['bedrock:InvokeModel', 'bedrock:InvokeModelWithResponseStream', 'bedrock:CountTokens'],
        resources: [
          `arn:aws:bedrock:${region}:${account}:inference-profile/${AGENT_INFERENCE_PROFILE_ID}`,
          ...INFERENCE_PROFILE_REGIONS.map((r) => `arn:aws:bedrock:${r}::foundation-model/${AGENT_MODEL_ID}`),
        ],
      }),
      // Runtime logs and OpenTelemetry output.
      new iam.PolicyStatement({
        sid: 'RuntimeLogs',
        actions: ['logs:CreateLogGroup', 'logs:CreateLogStream', 'logs:DescribeLogStreams',
          'logs:PutLogEvents', 'logs:FilterLogEvents', 'logs:GetLogEvents', 'logs:PutResourcePolicy'],
        resources: [`arn:aws:logs:${region}:${account}:log-group:/aws/bedrock-agentcore/runtimes/*`],
      }),
      // These actions do not support resource-level permissions.
      new iam.PolicyStatement({
        sid: 'TracesAndLogDiscovery',
        actions: ['xray:PutTraceSegments', 'xray:PutTelemetryRecords', 'logs:DescribeLogGroups'],
        resources: ['*'],
      }),
      // Short-term memory, used by the Strands session manager (DeleteEvent: message updates).
      new iam.PolicyStatement({
        sid: 'SessionEvents',
        actions: ['bedrock-agentcore:CreateEvent', 'bedrock-agentcore:GetEvent', 'bedrock-agentcore:ListEvents',
          'bedrock-agentcore:DeleteEvent', 'bedrock-agentcore:GetMemory'],
        resources: [memoryArn],
      }),
      // Long-term memory: read only, and only the namespaces the agent retrieves.
      ...['bedrock-agentcore:namespace', 'bedrock-agentcore:namespacePath'].map((key, i) =>
        new iam.PolicyStatement({
          sid: `RetrieveMemoryRecords${i}`,
          actions: ['bedrock-agentcore:RetrieveMemoryRecords', 'bedrock-agentcore:ListMemoryRecords'],
          resources: [memoryArn],
          conditions: { StringLike: { [key]: AGENT_MEMORY_NAMESPACES } },
        })),
      // Workload identity for the runtime itself (no credential providers or secrets).
      new iam.PolicyStatement({
        sid: 'WorkloadIdentity',
        actions: ['bedrock-agentcore:CreateWorkloadIdentity', 'bedrock-agentcore:GetWorkloadAccessTokenForUserId'],
        resources: [`arn:aws:bedrock-agentcore:${region}:${account}:workload-identity-directory/*`],
      }),
    ];
    role.attachInlinePolicy(new iam.Policy(this, 'AgentRuntimePolicy', { statements }));
    return role;
  }

  /** Put each seed item with a custom resource (re-applied only when the item changes). */
  private seed(table: dynamodb.Table, items: Record<string, unknown>[], key: string): void {
    for (const item of items) {
      const id = String(item[key]);
      const putItem: cr.AwsSdkCall = {
        service: 'DynamoDB',
        action: 'putItem',
        parameters: { TableName: table.tableName, Item: marshallItem(item) },
        physicalResourceId: cr.PhysicalResourceId.of(`${table.node.id}-${id}`),
      };
      new cr.AwsCustomResource(this, `Seed${table.node.id}${id.replace(/[^A-Za-z0-9]/g, '')}`, {
        onCreate: putItem,
        onUpdate: putItem,
        policy: cr.AwsCustomResourcePolicy.fromStatements([
          new iam.PolicyStatement({ actions: ['dynamodb:PutItem'], resources: [table.tableArn] }),
        ]),
        installLatestAwsSdk: false,
      });
    }
  }
}

type AttributeValue =
  | { S: string } | { N: string } | { BOOL: boolean } | { NULL: true }
  | { L: AttributeValue[] } | { M: Record<string, AttributeValue> };

export function marshall(value: unknown): AttributeValue {
  if (value === null || value === undefined) return { NULL: true };
  if (typeof value === 'string') return { S: value };
  if (typeof value === 'number') return { N: String(value) };
  if (typeof value === 'boolean') return { BOOL: value };
  if (Array.isArray(value)) return { L: value.map(marshall) };
  if (typeof value === 'object') return { M: marshallItem(value as Record<string, unknown>) };
  throw new Error(`Cannot marshall value of type ${typeof value}`);
}

export function marshallItem(item: Record<string, unknown>): Record<string, AttributeValue> {
  return Object.fromEntries(Object.entries(item).map(([k, v]) => [k, marshall(v)]));
}
