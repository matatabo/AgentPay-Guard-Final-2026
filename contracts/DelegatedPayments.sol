// SPDX-License-Identifier: MIT
pragma solidity 0.8.30;

/// @title Capped and revocable native test-ETH payments
/// @author MU JIAN
/// @notice Course prototype. Each policy escrows its own cap; no allowance to a wallet.
contract DelegatedPayments {
    struct Policy {
        address principal;
        address agent;
        address recipient;
        uint256 cap;
        uint256 spent;
        uint256 refunded;
        uint256 perPaymentCap;
        uint64 validFrom;
        uint64 expiresAt;
        bytes32 resourceHash;
        bool revoked;
    }

    mapping(bytes32 => Policy) public policies;
    mapping(bytes32 => mapping(bytes32 => bool)) public challengeUsed;
    bool private entered;

    event Granted(bytes32 indexed policyId, address indexed principal, address indexed agent,
        address recipient, uint256 cap, uint256 perPaymentCap, uint64 validFrom,
        uint64 expiresAt, bytes32 resourceHash);
    event Payment(bytes32 indexed policyId, bytes32 indexed challengeId, address indexed agent,
        address principal, address recipient, uint256 amount, bytes32 resourceHash);
    event Revoked(bytes32 indexed policyId, address indexed principal);
    event Refunded(bytes32 indexed policyId, address indexed principal, uint256 amount);

    modifier nonReentrant() {
        require(!entered, "REENTRANCY");
        entered = true;
        _;
        entered = false;
    }

    function grant(bytes32 policyId, address agent, address recipient, uint256 perPaymentCap,
        uint64 validFrom, uint64 expiresAt, bytes32 resourceHash) external payable {
        require(policyId != bytes32(0), "INVALID_POLICY_ID");
        require(policies[policyId].principal == address(0), "POLICY_EXISTS");
        require(agent != address(0) && recipient != address(0), "INVALID_ADDRESS");
        require(msg.value > 0 && perPaymentCap > 0 && perPaymentCap <= msg.value, "INVALID_CAP");
        require(expiresAt > validFrom && expiresAt > block.timestamp, "INVALID_EXPIRY");
        require(resourceHash != bytes32(0), "INVALID_RESOURCE");
        policies[policyId] = Policy(msg.sender, agent, recipient, msg.value, 0, 0,
            perPaymentCap, validFrom, expiresAt, resourceHash, false);
        emit Granted(policyId, msg.sender, agent, recipient, msg.value, perPaymentCap,
            validFrom, expiresAt, resourceHash);
    }

    function spend(bytes32 policyId, uint256 amount, bytes32 challengeId) external nonReentrant {
        Policy storage policy = policies[policyId];
        require(policy.principal != address(0), "UNKNOWN_POLICY");
        require(msg.sender == policy.agent, "UNAUTHORIZED_AGENT");
        require(!policy.revoked, "REVOKED");
        require(block.timestamp >= policy.validFrom, "NOT_YET_VALID");
        require(block.timestamp < policy.expiresAt, "EXPIRED");
        require(challengeId != bytes32(0) && !challengeUsed[policyId][challengeId], "REPLAY");
        require(amount > 0 && amount <= policy.perPaymentCap, "PER_PAYMENT_LIMIT");
        require(amount <= policy.cap - policy.spent - policy.refunded, "BUDGET_EXCEEDED");
        policy.spent += amount;
        challengeUsed[policyId][challengeId] = true;
        (bool sent,) = payable(policy.recipient).call{value: amount}("");
        require(sent, "TRANSFER_FAILED");
        emit Payment(policyId, challengeId, policy.agent, policy.principal,
            policy.recipient, amount, policy.resourceHash);
    }

    function revoke(bytes32 policyId) external {
        Policy storage policy = policies[policyId];
        require(policy.principal != address(0), "UNKNOWN_POLICY");
        require(msg.sender == policy.principal, "UNAUTHORIZED_PRINCIPAL");
        require(!policy.revoked, "ALREADY_REVOKED");
        policy.revoked = true;
        emit Revoked(policyId, msg.sender);
    }

    function refund(bytes32 policyId) external nonReentrant {
        Policy storage policy = policies[policyId];
        require(policy.principal != address(0), "UNKNOWN_POLICY");
        require(msg.sender == policy.principal, "UNAUTHORIZED_PRINCIPAL");
        require(policy.revoked || block.timestamp >= policy.expiresAt, "POLICY_ACTIVE");
        uint256 amount = policy.cap - policy.spent - policy.refunded;
        require(amount > 0, "NOTHING_TO_REFUND");
        policy.refunded += amount;
        (bool sent,) = payable(policy.principal).call{value: amount}("");
        require(sent, "TRANSFER_FAILED");
        emit Refunded(policyId, msg.sender, amount);
    }
}
