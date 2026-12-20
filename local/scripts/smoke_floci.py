"""Smoke test: the AWS APIs COA uses most, against Floci (run inside the compose network)."""
import json, uuid, boto3

ok = lambda name: print(f"OK   {name}")
run = uuid.uuid4().hex[:8]

def check(name, fn):
    try:
        fn(); ok(name)
    except Exception as e:  # report and continue
        print(f"FAIL {name}: {type(e).__name__}: {str(e)[:200]}")

def dynamodb():
    d = boto3.client("dynamodb")
    t = f"smoke-{run}"
    d.create_table(TableName=t, BillingMode="PAY_PER_REQUEST",
                   AttributeDefinitions=[{"AttributeName": "pk", "AttributeType": "S"}, {"AttributeName": "sk", "AttributeType": "S"},
                                         {"AttributeName": "g", "AttributeType": "S"}],
                   KeySchema=[{"AttributeName": "pk", "KeyType": "HASH"}, {"AttributeName": "sk", "KeyType": "RANGE"}],
                   GlobalSecondaryIndexes=[{"IndexName": "gsi1", "KeySchema": [{"AttributeName": "g", "KeyType": "HASH"}], "Projection": {"ProjectionType": "ALL"}}],
                   StreamSpecification={"StreamEnabled": True, "StreamViewType": "NEW_AND_OLD_IMAGES"})
    d.transact_write_items(TransactItems=[{"Put": {"TableName": t, "Item": {"pk": {"S": "a"}, "sk": {"S": "1"}, "g": {"S": "x"}},
                                                    "ConditionExpression": "attribute_not_exists(pk)"}}])
    assert d.query(TableName=t, IndexName="gsi1", KeyConditionExpression="g = :g", ExpressionAttributeValues={":g": {"S": "x"}})["Count"] == 1
    d.delete_table(TableName=t)

def s3():
    s = boto3.client("s3")
    b = f"smoke-{run}"
    s.create_bucket(Bucket=b); s.put_object(Bucket=b, Key="k.txt", Body=b"hi")
    assert s.get_object(Bucket=b, Key="k.txt")["Body"].read() == b"hi"
    url = s.generate_presigned_url("get_object", Params={"Bucket": b, "Key": "k.txt"})
    assert url.startswith("http://floci:4566"), url

def sqs():
    q = boto3.client("sqs"); u = q.create_queue(QueueName=f"smoke-{run}")["QueueUrl"]
    q.send_message(QueueUrl=u, MessageBody="m"); assert q.receive_message(QueueUrl=u)["Messages"][0]["Body"] == "m"

def ssm():
    c = boto3.client("ssm"); c.put_parameter(Name=f"/coa/smoke/{run}", Value="v", Type="String")
    assert c.get_parameter(Name=f"/coa/smoke/{run}")["Parameter"]["Value"] == "v"

def secrets():
    c = boto3.client("secretsmanager"); a = c.create_secret(Name=f"smoke-{run}", SecretString=json.dumps({"u": "x"}))["ARN"]
    assert json.loads(c.get_secret_value(SecretId=a)["SecretString"])["u"] == "x"

def sts():
    assert boto3.client("sts").get_caller_identity()["Account"]

def cognito():
    c = boto3.client("cognito-idp")
    pool = c.create_user_pool(PoolName=f"smoke-{run}")["UserPool"]["Id"]
    cl = c.create_user_pool_client(UserPoolId=pool, ClientName="web", ExplicitAuthFlows=["ALLOW_USER_PASSWORD_AUTH", "ALLOW_REFRESH_TOKEN_AUTH"])["UserPoolClient"]["ClientId"]
    c.admin_create_user(UserPoolId=pool, Username="alice", MessageAction="SUPPRESS")
    c.admin_set_user_password(UserPoolId=pool, Username="alice", Password="Passw0rd!x", Permanent=True)
    tok = c.initiate_auth(ClientId=cl, AuthFlow="USER_PASSWORD_AUTH", AuthParameters={"USERNAME": "alice", "PASSWORD": "Passw0rd!x"})
    idt = tok["AuthenticationResult"]["IdToken"]
    import base64
    claims = json.loads(base64.urlsafe_b64decode(idt.split(".")[1] + "=="))
    print("     id token iss:", claims.get("iss"), "aud:", claims.get("aud"))

def glue():
    g = boto3.client("glue"); g.create_database(DatabaseInput={"Name": f"smoke_{run}"})
    assert g.get_database(Name=f"smoke_{run}")["Database"]["Name"]

def stepfunctions():
    sf = boto3.client("stepfunctions")
    arn = sf.create_state_machine(name=f"smoke-{run}", roleArn="arn:aws:iam::000000000000:role/x",
                                  definition=json.dumps({"StartAt": "P", "States": {"P": {"Type": "Pass", "Result": {"x": 1}, "End": True}}}))["stateMachineArn"]
    ex = sf.start_execution(stateMachineArn=arn, input="{}")["executionArn"]
    import time
    for _ in range(20):
        d = sf.describe_execution(executionArn=ex)
        if d["status"] != "RUNNING": break
        time.sleep(0.2)
    assert d["status"] == "SUCCEEDED", d["status"]

def events():
    e = boto3.client("events"); e.put_events(Entries=[{"Source": "coa.smoke", "DetailType": "t", "Detail": "{}"}])

for n, f in [("dynamodb (GSI, transactions, streams)", dynamodb), ("s3 (+ presigned)", s3), ("sqs", sqs), ("ssm", ssm),
             ("secretsmanager", secrets), ("sts", sts), ("cognito (USER_PASSWORD_AUTH)", cognito), ("glue", glue),
             ("stepfunctions (Pass state)", stepfunctions), ("eventbridge", events)]:
    check(n, f)
