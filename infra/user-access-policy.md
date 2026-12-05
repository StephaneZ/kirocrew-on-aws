# IAM policy for people who connect to the crew over SSM

The template does not create IAM for the people who use the crew. Attach the policy
below (as an IAM policy on a role or SSO permission set) to each person who connects
through Session Manager, including Kiro Crew's Remote Crew `asg:<group>` target.

This is a documentation snippet only. Nothing here is a resource of the stack, so it
cannot change an existing stack. Replace `<ACCOUNT_ID>` and `<REGION>`.

## What it allows

| Action | Why |
|---|---|
| `ssm:StartSession` on tagged instances, with `SSM-SessionManagerRunShell` and `AWS-StartPortForwardingSession` | shell and port forward to the gateway (127.0.0.1:5476) |
| `ssm:SendCommand` on tagged instances, with `AWS-RunShellScript` | Remote Crew runs `kirocrew ...` on the host |
| `ssm:GetCommandInvocation`, `ssm:ListCommandInvocations`, `ssm:DescribeInstanceInformation`, `ssm:DescribeSessions`, `ssm:GetConnectionStatus` | read command output and instance state (no resource-level scoping exists for these) |
| `ssm:TerminateSession` on the caller's own sessions | close your own session |
| `autoscaling:DescribeAutoScalingGroups` | resolve `asg:<group>` to the current instance |

Instances are matched by tag, not by id, because an instance is replaced on every
self-heal or user-data change. The template propagates `Project=kirocrew-on-aws` and
`Owner=<OwnerTag>` to the instance. Narrow the condition to one stack with `Owner`.

## Policy

```json
{
  "Version": "2012-10-17",
  "Statement": [
    {
      "Sid": "StartSessionOnCrewInstances",
      "Effect": "Allow",
      "Action": "ssm:StartSession",
      "Resource": "arn:aws:ec2:<REGION>:<ACCOUNT_ID>:instance/*",
      "Condition": {
        "StringEquals": {
          "ssm:resourceTag/Project": "kirocrew-on-aws",
          "ssm:resourceTag/Owner": "kirocrew"
        }
      }
    },
    {
      "Sid": "SessionDocuments",
      "Effect": "Allow",
      "Action": "ssm:StartSession",
      "Resource": [
        "arn:aws:ssm:<REGION>:<ACCOUNT_ID>:document/SSM-SessionManagerRunShell",
        "arn:aws:ssm:<REGION>::document/AWS-StartPortForwardingSession"
      ]
    },
    {
      "Sid": "SendCommandOnCrewInstances",
      "Effect": "Allow",
      "Action": "ssm:SendCommand",
      "Resource": "arn:aws:ec2:<REGION>:<ACCOUNT_ID>:instance/*",
      "Condition": {
        "StringEquals": {
          "ssm:resourceTag/Project": "kirocrew-on-aws",
          "ssm:resourceTag/Owner": "kirocrew"
        }
      }
    },
    {
      "Sid": "RunShellScriptDocument",
      "Effect": "Allow",
      "Action": "ssm:SendCommand",
      "Resource": "arn:aws:ssm:<REGION>::document/AWS-RunShellScript"
    },
    {
      "Sid": "ReadCommandAndInstanceState",
      "Effect": "Allow",
      "Action": [
        "ssm:GetCommandInvocation",
        "ssm:ListCommandInvocations",
        "ssm:DescribeInstanceInformation",
        "ssm:DescribeSessions",
        "ssm:GetConnectionStatus"
      ],
      "Resource": "*"
    },
    {
      "Sid": "TerminateOwnSessions",
      "Effect": "Allow",
      "Action": "ssm:TerminateSession",
      "Resource": "arn:aws:ssm:*:*:session/${aws:username}-*"
    },
    {
      "Sid": "ResolveAsgTarget",
      "Effect": "Allow",
      "Action": "autoscaling:DescribeAutoScalingGroups",
      "Resource": "*"
    }
  ]
}
```

Set `ssm:resourceTag/Owner` to your stack's `OwnerTag` (the template default is
`kirocrew`), or delete that line to match any stack tagged `Project=kirocrew-on-aws`.
With SSO roles, `${aws:username}` is empty; use `${aws:userid}` instead.

## Read this before granting it

- `AWS-RunShellScript` is root on the host. Whoever holds it can read the state
  bucket credentials path, the connector tokens and the kiro-cli sign-in. Grant it
  only to people you would give root.
- Each person's machine also needs the AWS CLI v2 and the
  [Session Manager plugin](https://docs.aws.amazon.com/systems-manager/latest/userguide/session-manager-working-with-install-plugin.html).

## Not verified

Not tested against a live account. The action list and condition keys are written from
the AWS Systems Manager documentation and the review of this template, and Remote Crew's
exact calls were not traced. If Connect reports an access-denied, the CloudTrail event
names the missing action; `ec2:DescribeInstances` is the first candidate to add.
