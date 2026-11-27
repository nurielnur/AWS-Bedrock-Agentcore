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

interface ToolFunctionProps {
  functionName: string;
  handler: string;
  description: string;
  environment?: Record<string, string>;
}

export class BackendStack extends cdk.Stack {
  public readonly functions: Record<keyof typeof FUNCTION_NAMES, lambda.Function>;

  constructor(scope: Construct, id: string, props?: cdk.StackProps) {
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

    // --- Seed demo data -------------------------------------------------------------------
    this.seed(orders, seedData.orders, 'order_id');
    this.seed(customers, seedData.customers, 'customer_id');

    // --- Outputs --------------------------------------------------------------------------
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
