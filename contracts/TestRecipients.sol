// SPDX-License-Identifier: MIT
pragma solidity 0.8.30;

// Adversarial fixtures, never deployed by the public-testnet deployment script.
interface IPayments {
    function spend(bytes32 policyId, uint256 amount, bytes32 challengeId) external;
}

contract RejectingRecipient {
    receive() external payable { revert("REJECT_ETH"); }
}

contract ReentrantRecipient {
    IPayments private payments;
    bytes32 private policy;
    uint256 private amount;
    bool public reentryBlocked;

    function trigger(address target, bytes32 id, uint256 value, bytes32 challenge) external {
        payments = IPayments(target);
        policy = id;
        amount = value;
        payments.spend(id, value, challenge);
    }

    receive() external payable {
        try payments.spend(policy, amount, keccak256("reentrant-challenge")) {
            reentryBlocked = false;
        } catch {
            reentryBlocked = true;
        }
    }
}
